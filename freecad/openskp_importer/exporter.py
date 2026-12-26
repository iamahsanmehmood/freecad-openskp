"""FreeCAD SketchUp (.skp) exporter, built on OpenSKP.

Exports selected FreeCAD objects (plain shapes, merged-import compounds, or
imported ``App::Part`` / ``Assembly::AssemblyObject`` / ``App::Link``
hierarchies, including solid and textured materials, UVs, tags, and SketchUp
Hide flags) to native ``.skp`` files.
"""
from __future__ import annotations

import math
import os
import re
import shutil

import FreeCAD as App
import Part

from . import importer as _importer
from .importer import _is_type
from .textures import (
    INCH_TO_MM,
    _DEFAULT_FACE_RGBA,
    _PROCESS_MAT_CACHE,
    _PROCESS_TEX_CACHE,
    _apply_m12,
    _apply_sketchup_colorize_rgba,
    _decode_qimage_rgba,
    _doc_uid,
    _encode_rgba_png,
    _initial_side_diffuse_rgba,
    _is_straight_edge,
    _material_key,
    _parse_face_color_key,
    _parse_face_uvs_payload,
    _resolve_object_materials_and_blobs,
    _rgb_key,
    _safe_float,
    _safe_rgba_float,
    _safe_rgba_u8_list,
    _transform_normal_by_inv_m12,
)

def _wire_points_inches_with_local(wire, placement, local_inv=None):
    """Returns ``(world_pts_in, local_pts_in)`` in SketchUp inches for ``wire``:
    ``world_pts_in`` has ``placement`` applied, while ``local_pts_in`` strips the
    owning object's ``Placement`` via ``local_inv`` so per-face UV recipes stay
    anchored to unplaced local coordinates without swimming."""
    edges = wire.OrderedEdges
    if all(_is_straight_edge(e) for e in edges):
        raw_pts = [v.Point for v in wire.OrderedVertexes]
    else:
        raw_pts = []
        for e in edges:
            if _is_straight_edge(e):
                pts_e = [e.valueAt(e.FirstParameter), e.valueAt(e.LastParameter)]
            else:
                sweep = abs(e.LastParameter - e.FirstParameter) if hasattr(e.Curve, "Radius") else 2 * math.pi
                segs = max(4, round(24 * sweep / (2 * math.pi)))
                pts_e = list(e.discretize(Number=segs + 1))
            if e.Orientation == "Reversed":
                pts_e = pts_e[::-1]
            raw_pts.extend(pts_e[:-1])
    pts = []
    local_pts = []
    for pt in raw_pts:
        lp = local_inv.multVec(pt) if local_inv is not None else pt
        local_pts.append((lp.x / INCH_TO_MM, lp.y / INCH_TO_MM, lp.z / INCH_TO_MM))
        p = placement.multVec(pt)
        pts.append((p.x / INCH_TO_MM, p.y / INCH_TO_MM, p.z / INCH_TO_MM))
    return pts, local_pts

def _wire_points_inches(wire, placement):
    """A wire's ordered vertex points, in world space (``placement`` is an
    App.Matrix or App.Placement, anything with multVec) and converted from FreeCAD's native millimetres
    back to SketchUp's native inches. No closing/repeated final point -
    openskp's add_face expects the polygon open, matching how
    OrderedVertexes already returns it. Curved edges (circles/arcs) are
    discretised in wire traversal order so circular discs and holes survive
    export, while straight BSpline edges produced by OCCT's GTransform on
    sheared/scaled faces stay two-point segments."""
    pts, _ = _wire_points_inches_with_local(wire, placement)
    return pts

def _material_name(key):
    r, g, b, a100 = key
    name = f"Color_{r:02X}{g:02X}{b:02X}"
    if a100 < 100:
        name += f"_A{a100:02d}"
    return name

def _register_solid_material(builder, material_handle_by_key, used_mat_names, rgba, mname, stats=None):
    """Registers a solid-colour SketchUp material once per distinct
    ``(r, g, b, a100, name)`` tuple, sharing the deduplication table across
    plain ``Part::Feature`` objects and solid faces on textured objects."""
    ckey = _material_key(_safe_rgba_float(rgba))
    clean_name = (mname or "")[:120]
    skey = ("solid", *ckey, clean_name)
    if skey not in material_handle_by_key:
        r_i, g_i, b_i, a100 = ckey
        base_name = (clean_name or _material_name(ckey))[:120]
        skp_mname = (
            _unique_material_export_name(base_name, used_mat_names)
            if used_mat_names is not None
            else base_name
        )
        try:
            material_handle_by_key[skey] = builder.add_material(
                skp_mname, (r_i, g_i, b_i), opacity=None if a100 >= 100 else a100 / 100.0
            )
        except Exception:
            if stats is not None:
                stats["materials_failed"] = stats.get("materials_failed", 0) + 1
            return None
    return material_handle_by_key[skey]

def _register_face_materials(obj, builder, material_handle_by_key, used_mat_names=None, stats=None):
    """Returns a list of material handles, one per ``obj.Shape.Faces`` entry
    (``None`` where a face is unpainted or has no colour data).

    For objects imported from SketchUp, keeps each face's original SketchUp
    material name from ``SketchUpFaceMaterials`` whenever its current
    ``ViewObject.DiffuseColor`` still matches the imported colour in
    ``SketchUpFaceColors`` (and headlessly without ``ViewObject``), falling
    back to ``Color_RRGGBB`` only for faces recoloured in FreeCAD or created
    in FreeCAD (#55).
    """
    shape = obj.Shape
    n_faces = len(shape.Faces)
    if n_faces == 0:
        return []

    gui_colors = None
    if App.GuiUp and hasattr(obj, "ViewObject") and obj.ViewObject is not None:
        try:
            cand_c = list(obj.ViewObject.DiffuseColor)
            if len(cand_c) == n_faces:
                gui_colors = [_safe_rgba_float(c) for c in cand_c]
            elif len(cand_c) == 1:
                gui_colors = [_safe_rgba_float(cand_c[0])] * n_faces
        except Exception:
            gui_colors = None

    raw_mats = getattr(obj, "SketchUpFaceMaterials", None)
    raw_cols = getattr(obj, "SketchUpFaceColors", None)
    has_stored_mats = isinstance(raw_mats, (list, tuple)) and len(raw_mats) == n_faces
    has_stored_cols = isinstance(raw_cols, (list, tuple)) and len(raw_cols) == n_faces

    if gui_colors is None and not (has_stored_mats and has_stored_cols):
        return [None] * n_faces

    handles = []
    for i in range(n_faces):
        g_rgba = gui_colors[i] if gui_colors is not None else None
        if has_stored_mats:
            s_name = (str(raw_mats[i]).strip() if raw_mats[i] else "")
            s_key = _parse_face_color_key(raw_cols[i]) if has_stored_cols else None
            if g_rgba is not None:
                g_key = _material_key(g_rgba)
                if s_key is not None:
                    if g_key[:3] == s_key[:3] and abs(g_key[3] - s_key[3]) <= 2:
                        if s_name:
                            s_rgba = (s_key[0] / 255.0, s_key[1] / 255.0, s_key[2] / 255.0, s_key[3] / 100.0)
                            h = _register_solid_material(
                                builder, material_handle_by_key, used_mat_names, s_rgba, s_name, stats=stats
                            )
                        else:
                            h = None
                    else:
                        h = _register_solid_material(
                            builder, material_handle_by_key, used_mat_names, g_rgba, None, stats=stats
                        )
                else:
                    h = _register_solid_material(
                        builder,
                        material_handle_by_key,
                        used_mat_names,
                        g_rgba,
                        s_name or None,
                        stats=stats,
                    )
            else:
                if s_name and s_key is not None:
                    s_rgba = (s_key[0] / 255.0, s_key[1] / 255.0, s_key[2] / 255.0, s_key[3] / 100.0)
                    h = _register_solid_material(
                        builder, material_handle_by_key, used_mat_names, s_rgba, s_name, stats=stats
                    )
                else:
                    h = None
            handles.append(h)
        else:
            handles.append(
                _register_solid_material(
                    builder, material_handle_by_key, used_mat_names, g_rgba, None, stats=stats
                )
            )
    return handles

def _add_shape_faces(builder, shape, transform, stats, layer, material_handles):
    """Writes every face of ``shape`` with its points mapped through
    ``transform`` (an App.Matrix into world millimetres). A mirroring
    transform reverses each loop so the face keeps facing outwards."""
    mirrored = transform.determinant() < 0
    for i, face in enumerate(shape.Faces):
        material = material_handles[i] if material_handles else None
        if isinstance(face.Surface, (Part.Cylinder, Part.Cone, Part.Sphere, Part.Toroid)):
            try:
                tol = max(0.05, 0.01 * face.BoundBox.DiagonalLength)
                verts_mm, tris = face.tessellate(tol)
            except Exception:
                stats["faces_skipped"] += 1
                continue
            pts_in = []
            for v in verts_mm:
                p = transform.multVec(v)
                pts_in.append((p.x / INCH_TO_MM, p.y / INCH_TO_MM, p.z / INCH_TO_MM))
            for a, b, c in tris:
                tri_pts = [pts_in[a], pts_in[c], pts_in[b]] if mirrored else [pts_in[a], pts_in[b], pts_in[c]]
                try:
                    builder.add_face(tri_pts, layer=layer, material=material)
                    stats["faces_written"] += 1
                except Exception:
                    stats["faces_skipped"] += 1
            continue
        outer = face.OuterWire
        outer_pts = _wire_points_inches(outer, transform)
        if len(outer_pts) < 3:
            stats["faces_skipped"] += 1
            continue
        holes = []
        for w in face.Wires:
            if w.isSame(outer):
                continue
            hole_pts = _wire_points_inches(w, transform)
            if len(hole_pts) >= 3:
                holes.append(hole_pts[::-1] if mirrored else hole_pts)
        if mirrored:
            outer_pts = outer_pts[::-1]
        try:
            builder.add_face(outer_pts, holes=holes, layer=layer, material=material)
            stats["faces_written"] += 1
        except Exception:
            # A degenerate/non-planar/self-intersecting face from
            # arbitrary FreeCAD geometry (e.g. a curved NURBS face
            # flattened badly, or a sliver from a boolean operation)
            # isn't something openskp's writer can represent - skip it
            # rather than aborting the whole export.
            stats["faces_skipped"] += 1

def _parent_of(obj):
    for getter in ("getParentGroup", "getParentGeoFeatureGroup"):
        method = getattr(obj, getter, None)
        if method is not None:
            parent = method()
            if parent is not None:
                return parent
    return None

def _ancestors(obj):
    seen = set()
    parent = _parent_of(obj)
    while parent is not None and parent.Name not in seen:
        seen.add(parent.Name)
        yield parent
        parent = _parent_of(parent)

def _is_part_or_assembly(obj):
    return _is_type(obj, "App::Part") or _is_type(obj, "Assembly::AssemblyObject")

def _is_container(obj):
    return (
        _is_type(obj, "App::Link")
        or _is_part_or_assembly(obj)
        or _is_type(obj, "App::DocumentObjectGroup")
    )

def _can_export(obj):
    shape = getattr(obj, "Shape", None)
    return _is_container(obj) or (shape is not None and not shape.isNull())

def _direct_children(container):
    """A container's own children. An App::Part's Group also lists what sits
    in the plain groups inside it (the tag groups of an import), which are
    reached through those groups instead."""
    for child in container.Group:
        parent = _parent_of(child)
        if parent is None or parent.Name == container.Name:
            yield child

def _object_key(obj):
    """Identifies ``obj`` across every open document: names such as ``Part``
    and ``Body`` are unique only inside one of them."""
    name = getattr(obj, "Name", None)
    if not name:
        return str(id(obj))
    return getattr(getattr(obj, "Document", None), "Name", ""), name

def _shapes_made_from(obj):
    """The objects whose own shape is made from ``obj``: the Part::Cut of a
    tool, the Part::Fillet of a base. A link, a sketch placed on ``obj`` or a
    dimension uses ``obj`` too, but does not replace it."""
    return [
        user for user in getattr(obj, "InList", ())
        if _is_type(user, "Part::Feature") and not _is_type(user, "Part::Part2DObject")
    ]

def _is_from_sketchup(obj):
    """Whether the import made ``obj`` (it gives its objects properties in the
    group "SketchUp", and the merged layout's objects a name of their own)."""
    return getattr(obj, "Name", "").startswith("SketchUpImport_") or any(
        obj.getGroupOfProperty(name) == "SketchUp" for name in getattr(obj, "PropertiesList", ())
    )

def _is_left_out(child, container):
    """Whether ``child`` is hidden and stays out of the export: what a boolean
    was made from, or what the user hid. Imported content that is hidden with
    its SketchUp tag or by SketchUp's own Hide is still exported. A hidden
    plain group says nothing by itself; its children are looked at one by one."""
    if getattr(child, "Visibility", True) or getattr(child, "SketchUpHidden", False):
        return False
    if _shapes_made_from(child):
        return True
    if _is_type(child, "App::DocumentObjectGroup"):
        return False
    return not (_is_from_sketchup(child) or _is_from_sketchup(container))

def _is_definitions_group(obj):
    return bool(getattr(obj, "SketchUpDefinitions", False))

_ASSEMBLY_META_GROUPS = (
    "Assembly::JointGroup",
    "Assembly::ViewGroup",
    "Assembly::BomGroup",
    "Assembly::SimulationGroup",
)

def _is_texture_store(obj):
    return bool(getattr(obj, "IsSketchUpTextureStore", False))

def _is_skipped_export_group(obj):
    return (
        _is_definitions_group(obj)
        or bool(getattr(obj, "SketchUpAnnotations", False))
        or _is_texture_store(obj)
        or any(_is_type(obj, t) for t in _ASSEMBLY_META_GROUPS)
    )

def _export_leaves(exportList):
    """Yields ``(obj, shape, transform, layer)`` for every piece of geometry
    the selection shows, flattened into world space.

    The selection can be plain shapes (as before) or the hierarchy an import
    builds (#5, #22): App::Part and Assembly::AssemblyObject containers, tag
    groups and App::Link placements, each followed down to the Part::Features
    they show, with the links' placements and scale applied. An object whose
    ancestor is also selected is reached through that ancestor, not twice, and
    the hidden "SketchUp components" group (plus Assembly joint/view/BOM/
    simulation metadata groups) is skipped, since definitions sit at the
    origin and are already exported wherever a link places them.

    ``transform`` maps the shape's own points (which already include the
    object's own Placement) into world millimetres. ``layer`` is the nearest
    ``SketchUpLayer`` on the way down, else the selected object's Label (the
    rule for plain shapes: each object's Label is its tag)."""
    selected = {o.Name for o in exportList if hasattr(o, "Name")}

    def walk(obj, matrix, layer, through_link):
        if _is_skipped_export_group(obj):
            return
        layer = getattr(obj, "SketchUpLayer", "") or layer
        if _is_type(obj, "App::Link"):
            target = obj.LinkedObject
            if target is None:
                return
            link_matrix = obj.Placement.toMatrix()
            scale = getattr(obj, "ScaleVector", None)
            if scale is not None and (scale.x, scale.y, scale.z) != (1.0, 1.0, 1.0):
                s = App.Matrix()
                s.scale(scale)
                link_matrix = link_matrix * s
            if getattr(obj, "LinkTransform", False) and hasattr(target, "Placement"):
                link_matrix = link_matrix * target.Placement.toMatrix()
            yield from walk(target, matrix * link_matrix, layer, True)
            return
        # Only App::Part / Assembly::AssemblyObject are opened up: a PartDesign
        # Body is a container too, but its Shape (the tip) is the solid it stands for.
        if _is_part_or_assembly(obj):
            inner = matrix if through_link else matrix * obj.Placement.toMatrix()
            for child in _direct_children(obj):
                yield from walk(child, inner, layer, False)
            return
        if _is_type(obj, "App::DocumentObjectGroup"):
            for child in _direct_children(obj):
                yield from walk(child, matrix, layer, False)
            return
        shape = getattr(obj, "Shape", None)
        if shape is None or shape.isNull():
            return
        # The shape's points include the object's own Placement; through a
        # link the link's placement replaces it, so take it back out.
        leaf = matrix * obj.Placement.toMatrix().inverse() if through_link else matrix
        yield obj, shape, leaf, layer

    for obj in exportList:
        if any(a.Name in selected or _is_skipped_export_group(a) for a in _ancestors(obj)):
            continue
        parent_group = getattr(obj, "getParentGeoFeatureGroup", lambda: None)()
        base = parent_group.getGlobalPlacement().toMatrix() if parent_group is not None else App.Matrix()
        yield from walk(obj, base, getattr(obj, "Label", ""), False)

last_export_stats = None

def _loose_edge_count(shape):
    """The lines and arcs in ``shape`` that bound no face."""
    if shape.ShapeType == "Edge":
        return 1
    if shape.ShapeType == "Wire":
        return len(shape.Edges)
    if shape.ShapeType == "Compound":
        return sum(_loose_edge_count(s) for s in shape.SubShapes)
    return 0

_ANNOTATION_PROXY_TYPES = ("Text", "DraftText", "Label", "Dimension", "LinearDimension", "AngularDimension")

def _is_annotation(obj):
    """Whether ``obj`` is a text, a label or a dimension."""
    return (
        _is_type(obj, "App::Annotation")
        or _is_type(obj, "App::AnnotationLabel")
        or getattr(getattr(obj, "Proxy", None), "Type", None) in _ANNOTATION_PROXY_TYPES
    )

def _count_left_out(obj, stats):
    """Counts what ``obj`` shows that the export can't write: texts and
    dimensions (also those in an "Annotations" group) and meshes."""
    if getattr(obj, "SketchUpAnnotations", False):
        for child in getattr(obj, "Group", ()):
            _count_left_out(child, stats)
    elif _is_annotation(obj):
        stats["annotations_left_out"] = stats.get("annotations_left_out", 0) + 1
    elif hasattr(obj, "Mesh") or hasattr(obj, "Points"):
        stats["meshes_left_out"] = stats.get("meshes_left_out", 0) + 1

def _lost_on_export(stats):
    """What the export could not write, one phrase per kind, for the warning."""
    return [
        text.format(stats[key])
        for key, text in (
            ("loose_edges_left_out", "{} loose line(s) or arc(s)"),
            ("annotations_left_out", "{} text(s) or dimension(s)"),
            ("meshes_left_out", "{} mesh(es) or point cloud(s)"),
            ("faces_skipped", "{} face(s)"),
            ("materials_failed", "{} material(s), whose faces use the default one"),
        )
        if stats.get(key)
    ]

def _polygon_coplanar_and_valid(points, holes=()):
    """True when ``points`` (and any ``holes``) form a non-degenerate planar
    polygon within openskp.create's tolerance, so add_face() will accept it."""
    n = len(points)
    if n < 3:
        return False
    nx = ny = nz = 0.0
    for i in range(n):
        x0, y0, z0 = points[i]
        x1, y1, z1 = points[(i + 1) % n]
        nx += (y0 - y1) * (z0 + z1)
        ny += (z0 - z1) * (x0 + x1)
        nz += (x0 - x1) * (y0 + y1)
    length = math.sqrt(nx * nx + ny * ny + nz * nz)
    if length < 1e-9:
        return False
    nx, ny, nz = nx / length, ny / length, nz / length
    cx = sum(p[0] for p in points) / n
    cy = sum(p[1] for p in points) / n
    cz = sum(p[2] for p in points) / n
    d = nx * cx + ny * cy + nz * cz
    span = max(max(p[i] for p in points) - min(p[i] for p in points) for i in range(3))
    tol = max(span, 1.0) * 1e-6
    for p in points:
        if abs(nx * p[0] + ny * p[1] + nz * p[2] - d) > tol:
            return False
    for hole in holes:
        if len(hole) < 3:
            return False
        for p in hole:
            if abs(nx * p[0] + ny * p[1] + nz * p[2] - d) > tol:
                return False
    return True

def _object_local_inverse_matrix(obj):
    pl = getattr(obj, "Placement", None)
    if pl is None or pl.isIdentity():
        return None
    return pl.toMatrix().inverse()

def _tessellated_face_entries(face, i, transform, local_inv, mirrored):
    """Appendable ``_extract_shape_faces`` entries for ``face`` as triangles of
    its own tessellation, each facing the way the face does. ``None`` when
    FreeCAD can't tessellate it. A triangle without an area is left out;
    nothing is lost with it."""
    try:
        tol = max(0.05, 0.01 * face.BoundBox.DiagonalLength)
        verts_mm, tris = face.tessellate(tol)
    except Exception:
        return None
    pts_in = []
    loc_in = []
    v_nrms = []
    for v in verts_mm:
        lv = local_inv.multVec(v) if local_inv is not None else v
        loc_in.append((lv.x / INCH_TO_MM, lv.y / INCH_TO_MM, lv.z / INCH_TO_MM))
        p = transform.multVec(v)
        pts_in.append((p.x / INCH_TO_MM, p.y / INCH_TO_MM, p.z / INCH_TO_MM))
        try:
            u_p, v_p = face.Surface.parameter(v)
            v_nrms.append(face.normalAt(u_p, v_p))
        except Exception:
            v_nrms.append(None)
    entries = []
    for a, b, c in tris:
        va, vb, vc = verts_mm[a], verts_mm[b], verts_mm[c]
        cr = (vb - va).cross(vc - va)
        na = v_nrms[a]
        flip_brep = na is not None and cr.dot(na) < 0.0
        if flip_brep ^ mirrored:
            tri_pts = [pts_in[a], pts_in[c], pts_in[b]]
            tri_loc = [loc_in[a], loc_in[c], loc_in[b]]
        else:
            tri_pts = [pts_in[a], pts_in[b], pts_in[c]]
            tri_loc = [loc_in[a], loc_in[b], loc_in[c]]
        if _polygon_coplanar_and_valid(tri_pts):
            entries.append((tri_pts, [], i, tri_loc, -1.0 if mirrored else 1.0))
    return entries

def _extract_shape_faces(shape, transform, stats, local_inv=None):
    """Returns ``[(outer_pts, holes, face_idx, local_outer_pts, normal_sign), ...]``
    in inches for every valid face of ``shape`` mapped through ``transform``
    (mm), stripping ``obj.Placement`` via ``local_inv`` for ``local_outer_pts``.
    A face the writer can't take as one flat polygon (a curved surface of any
    kind, such as a loft, a sweep or the side of a Pad from a spline sketch,
    or a flat face a hair off its plane) is written as triangles of its own
    tessellation; only what can't be tessellated counts as skipped."""
    mirrored = transform.determinant() < 0
    extracted = []
    loose = _loose_edge_count(shape)
    if loose:
        stats["loose_edges_left_out"] = stats.get("loose_edges_left_out", 0) + loose
    for i, face in enumerate(shape.Faces):
        if isinstance(face.Surface, (Part.Cylinder, Part.Cone, Part.Sphere, Part.Toroid)):
            entries = _tessellated_face_entries(face, i, transform, local_inv, mirrored)
            if entries:
                extracted.extend(entries)
            else:
                stats["faces_skipped"] += 1
            continue
        outer = face.OuterWire
        outer_pts, local_outer_pts = _wire_points_inches_with_local(outer, transform, local_inv=local_inv)
        if len(outer_pts) < 3:
            stats["faces_skipped"] += 1
            continue
        holes = []
        for w in face.Wires:
            if w.isSame(outer):
                continue
            hole_pts = _wire_points_inches(w, transform)
            if len(hole_pts) >= 3:
                holes.append(hole_pts[::-1] if mirrored else hole_pts)
        if mirrored:
            outer_pts = outer_pts[::-1]
            local_outer_pts = local_outer_pts[::-1]
        if _polygon_coplanar_and_valid(outer_pts, holes):
            extracted.append((outer_pts, holes, i, local_outer_pts, -1.0 if mirrored else 1.0))
            continue
        entries = _tessellated_face_entries(face, i, transform, local_inv, mirrored)
        if entries:
            stats["faces_tessellated"] = stats.get("faces_tessellated", 0) + 1
            extracted.extend(entries)
        else:
            stats["faces_skipped"] += 1
    return extracted

def _scaled(matrix, scale):
    if scale is None or (scale.x, scale.y, scale.z) == (1.0, 1.0, 1.0):
        return matrix
    s = App.Matrix()
    s.scale(scale)
    return matrix * s

def _link_elements(link):
    """``(placement, scale)`` for every copy a link shows: one for a plain
    link, one per visible element for a link array (``ElementCount``).

    While an array shows its elements in the tree (``ShowElement``), they hold
    the placements and the link's own ``PlacementList`` can be out of date or
    empty; otherwise the lists hold them."""
    count = getattr(link, "ElementCount", 0) or 0
    if count <= 0:
        return [(None, None)]
    elements = list(getattr(link, "ElementList", ()))
    if elements:
        copies = [(e.Placement, getattr(e, "ScaleVector", None)) for e in elements]
    else:
        placements = list(getattr(link, "PlacementList", ()))
        scales = list(getattr(link, "ScaleList", ()))
        copies = [
            (placements[i] if i < len(placements) else None, scales[i] if i < len(scales) else None)
            for i in range(count)
        ]
    return [copy for i, copy in enumerate(copies) if link.isElementVisible(str(i)) != 0]

def _link_local_matrices(link, target, own_placement=True):
    """Where a link puts its target, once per copy it shows. A link that is
    itself the target of another link keeps its scale and its copies, but not
    its own placement (``own_placement=False``): the outer link replaces it."""
    base = _scaled(link.Placement.toMatrix() if own_placement else App.Matrix(), getattr(link, "ScaleVector", None))
    moved = getattr(link, "LinkTransform", False) and hasattr(target, "Placement")
    for placement, scale in _link_elements(link):
        matrix = _scaled(base if placement is None else base * placement.toMatrix(), scale)
        yield matrix * target.Placement.toMatrix() if moved else matrix

def _matrix_to_skp_instance(matrix):
    """App.Matrix (row-major 4x4, translation in mm) -> (matrix3x3, translation_in)."""
    m3 = (
        matrix.A11, matrix.A12, matrix.A13,
        matrix.A21, matrix.A22, matrix.A23,
        matrix.A31, matrix.A32, matrix.A33,
    )
    if all(abs(a - b) <= 1e-12 for a, b in zip(m3, (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0), strict=True)):
        m3 = None
    translation = (
        matrix.A14 / INCH_TO_MM,
        matrix.A24 / INCH_TO_MM,
        matrix.A34 / INCH_TO_MM,
    )
    return m3, translation

def _resolve_link_instance_name(link, target):
    label = getattr(link, "Label", "") or ""
    target_label = getattr(target, "Label", "") or ""
    props = getattr(link, "PropertiesList", ())
    if "SketchUpInstanceName" in props:
        stored = getattr(link, "SketchUpInstanceName", "") or ""
        expected_base = stored or target_label
        if (
            label == expected_base
            or (
                expected_base
                and re.sub(r"\d+$", "", label) == re.sub(r"\d+$", "", expected_base)
            )
            or (stored == "" and label in ("Component", "Group"))
        ):
            return stored
        return label
    if (
        label == target_label
        or (target_label and re.fullmatch(re.escape(target_label) + r"\d+", label))
        or re.fullmatch(r"Link\d*", label)
    ):
        return ""
    return label

def _unique_definition_name(base_name, used_names):
    base = (base_name or "Component").strip() or "Component"
    if base not in used_names:
        used_names.add(base)
        return base
    idx = 1
    while f"{base}#{idx}" in used_names:
        idx += 1
    cand = f"{base}#{idx}"
    used_names.add(cand)
    return cand

def _hidden_in_sketchup(obj):
    """Whether ``obj`` stands for something hidden in SketchUp itself (Edit >
    Hide): imported with ``SketchUpHidden`` and still hidden. Shown again in
    FreeCAD, it exports shown."""
    return bool(getattr(obj, "SketchUpHidden", False)) and not getattr(obj, "Visibility", True)

def _collect_export_plan(exportList, stats):
    """Collects component definitions reached via App::Link in bottom-up
    topological order alongside top-level instances and loose geometry (#28).
    Every leaf is ``(obj, extracted, layer, hidden)`` and every instance
    ``(name, definition key, m3, translation, layer, hidden)``, where
    ``hidden`` is SketchUp's Hide flag: set on what is hidden in SketchUp
    (``_hidden_in_sketchup``) and on everything inside it, up to the next
    definition. The last item returned is the set of tags to write hidden:
    those whose imported objects are all hidden."""
    selected = {_object_key(o) for o in exportList}
    definitions_by_key = {}
    ordered_definitions = []
    used_def_names = set()
    root_leaves = []
    root_instances = []
    tag_shown = {}

    def note_tag(obj, tag):
        """Records whether an imported ``obj`` shows its ``tag``. What is
        hidden by SketchUp's own Hide says nothing about the tag."""
        if tag and _is_from_sketchup(obj) and not _hidden_in_sketchup(obj):
            tag_shown[tag] = tag_shown.get(tag, False) or bool(getattr(obj, "Visibility", True))

    def shown_children(container):
        for child in _direct_children(container):
            if not _is_left_out(child, container):
                yield child
            elif not _is_skipped_export_group(child):
                stats["hidden_left_out"] = stats.get("hidden_left_out", 0) + 1

    def collect_definition(target, visiting):
        key = _object_key(target)
        if key in definitions_by_key:
            return definitions_by_key[key]
        if key in visiting:
            return None
        own_leaves = []
        child_instances = []

        def def_walk(obj, matrix, def_layer, is_root_target, hidden=False):
            if _is_skipped_export_group(obj):
                _count_left_out(obj, stats)
                return
            if not is_root_target:
                note_tag(obj, getattr(obj, "SketchUpLayer", ""))
            def_layer = getattr(obj, "SketchUpLayer", "") or def_layer
            if not is_root_target:
                hidden = hidden or _hidden_in_sketchup(obj)
            if _is_type(obj, "App::Link"):
                sub_target = obj.LinkedObject
                if sub_target is None:
                    return
                sub_plan = collect_definition(sub_target, visiting | {key})
                if sub_plan is None:
                    return
                inst_name = _resolve_link_instance_name(obj, sub_target)
                for local in _link_local_matrices(obj, sub_target, own_placement=not is_root_target):
                    m3, trans = _matrix_to_skp_instance(matrix * local)
                    child_instances.append((inst_name, sub_plan["key"], m3, trans, def_layer, hidden))
                return
            if _is_part_or_assembly(obj):
                inner = matrix if is_root_target else matrix * obj.Placement.toMatrix()
                for child in shown_children(obj):
                    def_walk(child, inner, def_layer, False, hidden)
                return
            if _is_type(obj, "App::DocumentObjectGroup"):
                for child in shown_children(obj):
                    def_walk(child, matrix, def_layer, False, hidden)
                return
            shape = getattr(obj, "Shape", None)
            if shape is None or shape.isNull():
                _count_left_out(obj, stats)
                return
            leaf = matrix * obj.Placement.toMatrix().inverse() if is_root_target else matrix
            extracted = _extract_shape_faces(shape, leaf, stats, local_inv=_object_local_inverse_matrix(obj))
            if extracted:
                own_leaves.append((obj, extracted, def_layer, hidden))

        def_walk(target, App.Matrix(), "", True)
        if not own_leaves and not child_instances:
            definitions_by_key[key] = None
            return None
        skp_name = _unique_definition_name(getattr(target, "Label", "") or "Component", used_def_names)
        plan = {
            "key": key,
            "name": skp_name,
            "leaves": own_leaves,
            "instances": child_instances,
        }
        definitions_by_key[key] = plan
        ordered_definitions.append(plan)
        return plan

    def root_walk(obj, matrix, layer, hidden=False):
        if _is_skipped_export_group(obj):
            _count_left_out(obj, stats)
            return
        note_tag(obj, getattr(obj, "SketchUpLayer", ""))
        layer = getattr(obj, "SketchUpLayer", "") or layer
        hidden = hidden or _hidden_in_sketchup(obj)
        if _is_type(obj, "App::Link"):
            target = obj.LinkedObject
            if target is None:
                return
            def_plan = collect_definition(target, frozenset())
            if def_plan is None:
                return
            inst_name = _resolve_link_instance_name(obj, target)
            for local in _link_local_matrices(obj, target):
                m3, trans = _matrix_to_skp_instance(matrix * local)
                root_instances.append((inst_name, def_plan["key"], m3, trans, layer, hidden))
            return
        if _is_part_or_assembly(obj):
            inner = matrix * obj.Placement.toMatrix()
            for child in shown_children(obj):
                root_walk(child, inner, layer, hidden)
            return
        if _is_type(obj, "App::DocumentObjectGroup"):
            for child in shown_children(obj):
                root_walk(child, matrix, layer, hidden)
            return
        shape = getattr(obj, "Shape", None)
        if shape is None or shape.isNull():
            _count_left_out(obj, stats)
            return
        extracted = _extract_shape_faces(shape, matrix, stats, local_inv=_object_local_inverse_matrix(obj))
        if extracted:
            root_leaves.append((obj, extracted, layer, hidden))

    for obj in exportList:
        ancestors = list(_ancestors(obj))
        if any(_object_key(a) in selected for a in ancestors):
            continue
        if any(_is_skipped_export_group(a) for a in ancestors):
            _count_left_out(obj, stats)
            continue
        # Selected on its own, a hidden object is exported; selected together
        # with the boolean made from it, only the boolean is.
        if not getattr(obj, "Visibility", True) and any(_object_key(u) in selected for u in _shapes_made_from(obj)):
            stats["hidden_left_out"] = stats.get("hidden_left_out", 0) + 1
            continue
        parent_group = getattr(obj, "getParentGeoFeatureGroup", lambda: None)()
        base = parent_group.getGlobalPlacement().toMatrix() if parent_group is not None else App.Matrix()
        inherited_tag = getattr(obj, "SketchUpLayer", "") or next(
            (getattr(a, "SketchUpLayer", "") for a in _ancestors(obj) if getattr(a, "SketchUpLayer", "")),
            "",
        )
        if inherited_tag:
            initial_layer = inherited_tag
        elif _is_type(obj, "App::Link"):
            initial_layer = ""
        else:
            initial_layer = getattr(obj, "Label", "")
            if not _is_container(obj):
                note_tag(obj, initial_layer)  # the merged layout: one object per tag
        # Selected inside something hidden in SketchUp: hidden too.
        root_walk(obj, base, initial_layer, any(_hidden_in_sketchup(a) for a in _ancestors(obj)))

    hidden_tags = {tag for tag, shown in tag_shown.items() if not shown}
    return ordered_definitions, root_leaves, root_instances, hidden_tags

def _unique_material_export_name(base_name, used_mat_names):
    base = (base_name or "Material").strip() or "Material"
    if base not in used_mat_names:
        used_mat_names.add(base)
        return base
    idx = 1
    while f"{base}_{idx}" in used_mat_names:
        idx += 1
    cand = f"{base}_{idx}"
    used_mat_names.add(cand)
    return cand

def _export_texture_bytes_and_ext(raw_bytes, mat_info):
    """Returns ``(png_or_jpeg_bytes, ext)`` accepted by
    ``openskp.create``'s textured material writer (PNG/JPEG), or ``None``."""
    if not isinstance(mat_info, dict):
        return None
    colorized = bool(mat_info.get("colorized", False))
    if not colorized and raw_bytes:
        if len(raw_bytes) >= 8 and raw_bytes[:8] == b"\x89PNG\r\n\x1a\n":
            return raw_bytes, ".png"
        if len(raw_bytes) >= 3 and raw_bytes[0] == 0xFF and raw_bytes[1] == 0xD8 and raw_bytes[2] == 0xFF:
            return raw_bytes, ".jpg"
    fname_raw = mat_info.get("filename", "")
    decoded = _decode_qimage_rgba(raw_bytes, fname_raw if isinstance(fname_raw, str) else "")
    if decoded is None:
        return None
    w, h, rgba_top_down = decoded
    if colorized:
        import numpy as np

        arr = np.frombuffer(rgba_top_down, dtype=np.uint8).reshape((h, w, 4))
        rgba_col = _safe_rgba_u8_list(mat_info.get("rgba"), default=(255, 255, 255, 255))
        ctype = int(_safe_float(mat_info.get("colorize_type", 0), 0.0))
        arr = _apply_sketchup_colorize_rgba(arr, rgba_col[:3], ctype)
        rgba_top_down = arr.tobytes()
    return _encode_rgba_png(w, h, rgba_top_down), ".png"

def _builder_add_texture_material_bytes(
    builder, name, bare_fn, img_bytes, applied_width=1.0, applied_height=1.0, opacity=None
):
    """Registers an image-textured material from in-memory PNG/JPEG ``img_bytes``
    using public ``SkpBuilder.add_texture_material(..., filename=bare_fn)``
    (openskp#667) so ``CMaterial`` stores only ``bare_fn`` and zero host paths."""
    import tempfile

    ext = os.path.splitext(bare_fn or "")[1] or ".png"
    fd, tmp_path = tempfile.mkstemp(suffix=ext)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(img_bytes)
        return builder.add_texture_material(
            name,
            tmp_path,
            applied_width=applied_width,
            applied_height=applied_height,
            opacity=opacity,
            filename=bare_fn,
        )
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass

def _register_export_object_faces(obj, builder, material_handle_by_key, used_mat_names, stats=None):
    """Returns ``[(front_handle, back_handle, front_uv_fn, back_uv_fn), ...]``
    (one entry per ``obj.Shape.Faces``), handling both textured
    ``Part::FeaturePython`` objects (#30, headless and GUI alike) and plain
    ``Part::Feature`` ``DiffuseColor`` objects."""
    import hashlib
    from openskp._face_groups import compute_face_uv, face_uv_basis

    doc_uid = _doc_uid(getattr(obj, "Document", None))
    shape = obj.Shape
    payload = _parse_face_uvs_payload(getattr(obj, "SketchUpFaceUVsJSON", "") or "")
    face_records = payload.get("faces") if payload is not None else ()
    if face_records and len(face_records) == len(shape.Faces):
        mats_dict, blobs_dict = _resolve_object_materials_and_blobs(obj)
        gui_colors = None
        if App.GuiUp and hasattr(obj, "ViewObject") and obj.ViewObject is not None:
            try:
                cand_c = list(obj.ViewObject.DiffuseColor)
                if len(cand_c) == len(shape.Faces):
                    gui_colors = [_safe_rgba_float(c) for c in cand_c]
                elif len(cand_c) == 1 and len(shape.Faces) >= 1:
                    gui_colors = [_safe_rgba_float(cand_c[0])] * len(shape.Faces)
            except Exception:
                gui_colors = None

        def _reg_solid_fallback(rgba, mname):
            return _register_solid_material(
                builder, material_handle_by_key, used_mat_names, rgba, mname, stats=stats
            )

        def _reg_side(side_entry, gui_rgba_override=None, local_normal_sign=1.0, alpha_only_override=None):
            if side_entry is None:
                if gui_rgba_override is not None:
                    return _reg_solid_fallback(gui_rgba_override, None), None
                return None, None
            if side_entry[0] == "t" and len(side_entry) >= 5 and isinstance(side_entry[1], str):
                mk = side_entry[1]
                minfo = mats_dict.get(mk) if isinstance(mats_dict, dict) else None
                if minfo is None:
                    minfo = _PROCESS_MAT_CACHE.get(mk, doc_uid=doc_uid)
                if isinstance(minfo, dict):
                    init_rgba = _initial_side_diffuse_rgba(side_entry, mats_dict, doc_uid=doc_uid)
                    if gui_rgba_override is not None and _rgb_key(gui_rgba_override) != _rgb_key(init_rgba):
                        return _reg_solid_fallback(gui_rgba_override, None), None
                    tid = minfo.get("tex_id")
                    raw_b = blobs_dict.get(tid) if (isinstance(tid, str) and tid and blobs_dict is not None) else None
                    if raw_b is None and isinstance(tid, str) and tid:
                        raw_b = _PROCESS_TEX_CACHE.get(tid, doc_uid=doc_uid)
                    try:
                        prep = _export_texture_bytes_and_ext(raw_b, minfo) if raw_b else None
                    except Exception:
                        prep = None
                    if prep is not None:
                        img_bytes, ext = prep
                        tw = _safe_float(minfo.get("tile_w"), 1.0)
                        th = _safe_float(minfo.get("tile_h"), 1.0)
                        if tw <= 1e-12:
                            tw = 1.0
                        if th <= 1e-12:
                            th = 1.0
                        if gui_rgba_override is not None:
                            op = max(0.0, min(1.0, _safe_float(gui_rgba_override[3], 1.0)))
                        elif alpha_only_override is not None:
                            op = max(0.0, min(1.0, _safe_float(alpha_only_override, 1.0)))
                        else:
                            op = max(0.0, min(1.0, _safe_float(minfo.get("opacity", 1.0), 1.0)))
                        base_mname = str(minfo.get("name") or "TexturedMaterial")[:120]
                        img_digest = hashlib.sha256(img_bytes).hexdigest()[:24]
                        dkey = ("tex", img_digest, round(tw, 6), round(th, 6), round(op, 4), base_mname)
                        handle = material_handle_by_key.get(dkey)
                        if handle is None and dkey not in material_handle_by_key:
                            try:
                                skp_mname = _unique_material_export_name(base_mname, used_mat_names)
                                orig_fn = os.path.basename(str(minfo.get("filename") or "").replace("\\", "/"))
                                stem = os.path.splitext(orig_fn)[0] if orig_fn else f"tex_{len(material_handle_by_key)}"
                                safe_stem = "".join(c if (c.isalnum() or c in "_-") else "_" for c in stem).strip("_")[:32] or "tex"
                                bare_fn = f"{safe_stem}_{img_digest[:8]}{ext}"
                                handle = _builder_add_texture_material_bytes(
                                    builder,
                                    skp_mname,
                                    bare_fn,
                                    img_bytes,
                                    applied_width=tw,
                                    applied_height=th,
                                    opacity=None if op >= 1.0 - 1e-6 else op,
                                )
                                material_handle_by_key[dkey] = handle
                            except Exception:
                                material_handle_by_key[dkey] = None
                                if stats is not None:
                                    stats["materials_failed"] = stats.get("materials_failed", 0) + 1
                                handle = None
                        if handle is not None:
                            basis_raw = side_entry[2]
                            uv_xf = tuple(side_entry[3]) if isinstance(side_entry[3], (list, tuple)) else None
                            inv_m12 = side_entry[4] if isinstance(side_entry[4], (list, tuple)) else None

                            def _uv_fn(
                                p_shape_in,
                                tri_local_normal=None,
                                _b=basis_raw,
                                _xf=uv_xf,
                                _inv=inv_m12,
                                _tw=tw,
                                _th=th,
                                _ns=local_normal_sign,
                            ):
                                p_def = _apply_m12(_inv, p_shape_in)
                                if isinstance(_b, (list, tuple)) and len(_b) == 3:
                                    xr, yr = face_uv_basis(
                                        (
                                            _safe_float(_b[0], 0.0),
                                            _safe_float(_b[1], 0.0),
                                            _safe_float(_b[2], 1.0),
                                        )
                                    )
                                elif tri_local_normal is not None:
                                    n_use = (
                                        (tri_local_normal[0] * _ns, tri_local_normal[1] * _ns, tri_local_normal[2] * _ns)
                                        if _ns < 0.0
                                        else tri_local_normal
                                    )
                                    xr, yr = face_uv_basis(_transform_normal_by_inv_m12(n_use, _inv))
                                else:
                                    xr, yr = face_uv_basis((0.0, 0.0, 1.0))
                                return compute_face_uv(p_def, xr, yr, _xf, _tw, _th)

                            return handle, _uv_fn
                    rc = _safe_rgba_u8_list(minfo.get("rgba"), default=(200, 200, 200, 255))
                    op = (
                        max(0.0, min(1.0, _safe_float(gui_rgba_override[3], 1.0)))
                        if gui_rgba_override is not None
                        else max(0.0, min(1.0, _safe_float(minfo.get("opacity", 1.0), 1.0)))
                    )
                    rgba = (rc[0] / 255.0, rc[1] / 255.0, rc[2] / 255.0, op)
                    return _reg_solid_fallback(rgba, minfo.get("name")), None
                if stats is not None:
                    stats["materials_failed"] = stats.get("materials_failed", 0) + 1
                return None, None

            stored_rgba = _safe_rgba_float(side_entry[1:5]) if len(side_entry) >= 5 else _DEFAULT_FACE_RGBA
            mname = side_entry[5] if (len(side_entry) >= 6 and isinstance(side_entry[5], str)) else None
            if gui_rgba_override is not None:
                if _rgb_key(gui_rgba_override) != _rgb_key(stored_rgba):
                    rgba = gui_rgba_override
                    mname = None
                    is_painted = True
                elif abs(gui_rgba_override[3] - stored_rgba[3]) > 1e-2:
                    rgba = (stored_rgba[0], stored_rgba[1], stored_rgba[2], gui_rgba_override[3])
                    is_painted = True
                else:
                    rgba = stored_rgba
                    is_painted = mname is not None
            else:
                rgba = stored_rgba
                is_painted = mname is not None
            if not is_painted:
                return None, None
            return _reg_solid_fallback(rgba, mname), None

        specs = []
        for f_idx, rec in enumerate(face_records):
            front_e, back_e = rec[0], rec[1]
            flipped = 1 if (rec[2] is True or rec[2] == 1) else 0
            ns_skp = -1.0 if flipped else 1.0
            g_override = gui_colors[f_idx] if gui_colors is not None else None
            f_orig_h, f_orig_uv = _reg_side(front_e, gui_rgba_override=g_override, local_normal_sign=ns_skp)
            if back_e is None:
                b_orig_h, b_orig_uv = f_orig_h, f_orig_uv
            else:
                back_alpha = None
                if g_override is not None:
                    init_f = _initial_side_diffuse_rgba(front_e, mats_dict, doc_uid=doc_uid)
                    if _rgb_key(g_override) == _rgb_key(init_f) and abs(g_override[3] - init_f[3]) > 1e-2:
                        back_alpha = g_override[3]
                b_orig_h, b_orig_uv = _reg_side(
                    back_e, gui_rgba_override=None, local_normal_sign=ns_skp, alpha_only_override=back_alpha
                )
            if flipped:
                f_h, f_uv, b_h, b_uv = b_orig_h, b_orig_uv, f_orig_h, f_orig_uv
            else:
                f_h, f_uv, b_h, b_uv = f_orig_h, f_orig_uv, b_orig_h, b_orig_uv
            specs.append((f_h, b_h, f_uv, b_uv))
        return specs

    solid_handles = _register_face_materials(
        obj, builder, material_handle_by_key, used_mat_names=used_mat_names, stats=stats
    )
    return [(h, None, None, None) for h in solid_handles]

def _object_face_tag_names(obj):
    """Returns per-face explicit SketchUp tag names from ``SketchUpFaceTags``
    when its length matches ``obj.Shape.Faces``, else ``None``."""
    shape = getattr(obj, "Shape", None)
    if shape is None or shape.isNull():
        return None
    raw_tags = getattr(obj, "SketchUpFaceTags", None)
    if not isinstance(raw_tags, (list, tuple)) or len(raw_tags) != len(shape.Faces):
        return None
    return [(str(t).strip() if t else "") for t in raw_tags]

def _build_three_uv_pins(outer_pts, local_pts, uv_fn, normal_sign=1.0):
    """Selects 3 well-separated non-collinear polygon vertices in O(N) time
    using scale-relative area and UV-determinant thresholds, returning
    ``[(outer_pt, (u, v)), ...]`` for ``add_face(front_uv=..., back_uv=...)``,
    or ``None`` if no non-degenerate triple exists."""
    if uv_fn is None or len(outer_pts) < 3 or len(local_pts) != len(outer_pts):
        return None
    n = len(outer_pts)
    ax, ay, az = outer_pts[0]

    # Pass 1 (O(N)): find vertex i1 farthest from vertex 0.
    best_j = -1
    best_d2 = 0.0
    for j in range(1, n):
        dx = outer_pts[j][0] - ax
        dy = outer_pts[j][1] - ay
        dz = outer_pts[j][2] - az
        d2 = dx * dx + dy * dy + dz * dz
        if d2 > best_d2:
            best_d2 = d2
            best_j = j
    if best_j < 0 or best_d2 <= 1e-20:
        return None

    e1x = outer_pts[best_j][0] - ax
    e1y = outer_pts[best_j][1] - ay
    e1z = outer_pts[best_j][2] - az

    # Pass 2 (O(N)): collect up to 4 vertices maximizing |e1 x (p_k - p_0)|^2
    # above a scale-relative collinearity threshold (1e-12 * |e1|^4).
    area2_min = 1e-12 * (best_d2 * best_d2)
    top_k = []
    for k in range(1, n):
        if k == best_j:
            continue
        e2x = outer_pts[k][0] - ax
        e2y = outer_pts[k][1] - ay
        e2z = outer_pts[k][2] - az
        crx = e1y * e2z - e1z * e2y
        cry = e1z * e2x - e1x * e2z
        crz = e1x * e2y - e1y * e2x
        area2 = crx * crx + cry * cry + crz * crz
        if area2 <= area2_min:
            continue
        if len(top_k) < 4:
            top_k.append((area2, k))
            top_k.sort(reverse=True)
        elif area2 > top_k[-1][0]:
            top_k[-1] = (area2, k)
            top_k.sort(reverse=True)

    if not top_k:
        return None

    k0 = top_k[0][1]
    ia, ib, ic = sorted((0, best_j, k0))
    pa, pb, pc = local_pts[ia], local_pts[ib], local_pts[ic]
    lex, ley, lez = pb[0] - pa[0], pb[1] - pa[1], pb[2] - pa[2]
    lfx, lfy, lfz = pc[0] - pa[0], pc[1] - pa[1], pc[2] - pa[2]
    tnx = (ley * lfz - lez * lfy) * normal_sign
    tny = (lez * lfx - lex * lfz) * normal_sign
    tnz = (lex * lfy - ley * lfx) * normal_sign
    tlen = math.sqrt(tnx * tnx + tny * tny + tnz * tnz)
    tri_n = (tnx / tlen, tny / tlen, tnz / tlen) if tlen > 1e-12 else (0.0, 0.0, 1.0)

    u0, v0 = uv_fn(local_pts[0], tri_n)
    u1, v1 = uv_fn(local_pts[best_j], tri_n)
    du1, dv1 = u1 - u0, v1 - v0
    d1_uv2 = du1 * du1 + dv1 * dv1
    for _area2, k in top_k:
        uk, vk = uv_fn(local_pts[k], tri_n)
        duk, dvk = uk - u0, vk - v0
        uv_det = du1 * dvk - dv1 * duk
        uv_span2 = max(d1_uv2, duk * duk + dvk * dvk)
        if uv_span2 > 1e-30 and abs(uv_det) > 1e-7 * uv_span2:
            return [(outer_pts[0], (u0, v0)), (outer_pts[best_j], (u1, v1)), (outer_pts[k], (uk, vk))]
    return None

def _write_extracted_faces(
    target_builder,
    extracted,
    stats,
    layer_handle,
    face_material_specs,
    hidden=False,
    face_layer_handles=None,
):
    for item in extracted:
        if len(item) == 5:
            outer_pts, holes, face_idx, local_pts, n_sign = item
        elif len(item) == 4:
            outer_pts, holes, face_idx, local_pts = item
            n_sign = 1.0
        else:
            outer_pts, holes, face_idx = item
            local_pts = outer_pts
            n_sign = 1.0
        spec = face_material_specs[face_idx] if face_material_specs and face_idx < len(face_material_specs) else None
        if isinstance(spec, tuple):
            front_mat, back_mat, front_uv_fn, back_uv_fn = spec
        else:
            front_mat, back_mat, front_uv_fn, back_uv_fn = spec, None, None, None
        face_layer = (
            face_layer_handles[face_idx]
            if (
                face_layer_handles
                and face_idx < len(face_layer_handles)
                and face_layer_handles[face_idx] is not None
            )
            else layer_handle
        )
        front_uv = _build_three_uv_pins(outer_pts, local_pts, front_uv_fn, normal_sign=n_sign) if front_mat is not None else None
        back_uv = _build_three_uv_pins(outer_pts, local_pts, back_uv_fn, normal_sign=n_sign) if back_mat is not None else None
        try:
            target_builder.add_face(
                outer_pts,
                holes=holes,
                layer=face_layer,
                material=front_mat,
                back_material=back_mat,
                front_uv=front_uv,
                back_uv=back_uv,
                hidden=hidden,
            )
            stats["faces_written"] += 1
            stats["hidden_faces_written"] += int(hidden)
        except Exception:
            if front_uv is not None or back_uv is not None:
                try:
                    target_builder.add_face(
                        outer_pts,
                        holes=holes,
                        layer=face_layer,
                        material=front_mat,
                        back_material=back_mat,
                        hidden=hidden,
                    )
                    stats["faces_written"] += 1
                    stats["hidden_faces_written"] += int(hidden)
                    continue
                except Exception as exc:
                    App.Console.PrintLog(f"openskp export: skipping non-planar/triangulated face: {exc}\n")
            stats["faces_skipped"] += 1

def _write_file(filename, data):
    """Writes ``data`` next to ``filename`` and then puts it in its place, so
    a write that fails halfway (a full disk) leaves an existing file whole."""
    filename = os.path.realpath(filename)
    temporary = f"{filename}.{os.getpid()}.tmp"
    try:
        with open(temporary, "xb") as f:
            f.write(data)
        if os.path.exists(filename):
            shutil.copymode(filename, temporary)
        os.replace(temporary, filename)
    except BaseException:
        if os.path.exists(temporary):
            os.remove(temporary)
        raise

def export(exportList, filename):
    """Called by FreeCAD when exporting to .skp (File > Export).

    Preserves component hierarchy (#28): each definition (App::Part,
    Assembly::AssemblyObject, or linked shape) reached through ``App::Link``
    becomes one SketchUp component definition via
    ``builder.add_component_definition(...)`` in bottom-up order, and each
    ``App::Link`` becomes an instance via ``add_instance(...)`` carrying its
    placement, non-uniform scale and mirroring (``matrix3x3``) and its
    ``SketchUpLayer`` tag. Plain objects outside links (such as merged-import
    compounds, sheared copies, or standalone FreeCAD shapes) stay loose
    geometry at the file's root, keeping the flat export as a fallback. What
    can't be written is counted, and one warning at the end lists it.

    What was hidden in SketchUp itself (Edit > Hide) and is still hidden
    (``_hidden_in_sketchup``) is written with SketchUp's Hide flag: faces with
    ``add_face(hidden=True)``, placements with ``add_instance(hidden=True)``.

    Tags come from per-face ``SketchUpFaceTags`` when present (#55), otherwise
    ``SketchUpLayer`` on imported tag groups and links; for plain objects that
    were never part of an imported hierarchy, each object's ``Label`` becomes
    its SketchUp tag. Textured ``Part::FeaturePython`` objects (#30) export
    their textured materials and per-face front/back UVs (in both headless and
    GUI sessions); plain ``Part::Feature`` objects preserve original SketchUp
    material names from ``SketchUpFaceMaterials`` / ``SketchUpFaceColors`` (#55)
    when unchanged (in both headless and GUI sessions) and export
    ``Color_RRGGBB`` materials for faces recoloured or created in FreeCAD.
    """
    global last_export_stats

    openskp_mod = _importer._ensure_openskp_for_command()
    if openskp_mod is None:
        return None

    builder = openskp_mod.create()
    stats = {
        "faces_written": 0, "faces_skipped": 0, "objects_skipped": 0,
        "definitions_written": 0, "instances_written": 0,
        "materials_written": 0, "materials_failed": 0, "layers_written": 0,
        "hidden_faces_written": 0, "hidden_instances_written": 0,
        "hidden_left_out": 0, "loose_edges_left_out": 0,
        "annotations_left_out": 0, "meshes_left_out": 0,
        "hidden_layers_written": 0, "warnings": [],
    }
    stats["objects_skipped"] = sum(
        1 for o in exportList if not _can_export(o) and not _is_texture_store(o)
    )
    ordered_definitions, root_leaves, root_instances, hidden_tags = _collect_export_plan(exportList, stats)

    # openskp's writer requires materials, then layers, then component
    # definitions, then root-level faces and instances, in that exact order.
    material_handle_by_key = {}
    used_mat_names = set()
    object_material_specs = {}
    all_leaf_objs = [obj for plan in ordered_definitions for obj, _, _, _ in plan["leaves"]] + [
        obj for obj, _, _, _ in root_leaves
    ]
    for obj in all_leaf_objs:
        if id(obj) not in object_material_specs:
            object_material_specs[id(obj)] = _register_export_object_faces(
                obj, builder, material_handle_by_key, used_mat_names, stats=stats
            )

    layer_names = []
    for plan in ordered_definitions:
        layer_names.extend(layer for _, _, layer, _ in plan["leaves"])
        layer_names.extend(layer for _, _, _, _, layer, _ in plan["instances"])
    layer_names.extend(layer for _, _, layer, _ in root_leaves)
    layer_names.extend(layer for _, _, _, _, layer, _ in root_instances)

    object_face_tag_lists = {}
    for obj in all_leaf_objs:
        if id(obj) not in object_face_tag_lists:
            ftags = _object_face_tag_names(obj)
            object_face_tag_lists[id(obj)] = ftags
            if ftags:
                layer_names.extend(ftags)

    layer_handle_by_label = {}
    for layer in layer_names:
        if layer and layer != "Layer0" and layer not in layer_handle_by_label:
            layer_handle_by_label[layer] = builder.add_layer(layer, hidden=layer in hidden_tags)
            stats["hidden_layers_written"] += int(layer in hidden_tags)

    object_face_layer_handles = {
        oid: [layer_handle_by_label.get(t) if (t and t != "Layer0") else None for t in ftags]
        for oid, ftags in object_face_tag_lists.items()
        if ftags
    }

    def_handles = {}
    for plan in ordered_definitions:
        with builder.add_component_definition(plan["name"]) as db:
            for obj, extracted, layer, hidden in plan["leaves"]:
                _write_extracted_faces(
                    db,
                    extracted,
                    stats,
                    layer_handle_by_label.get(layer),
                    object_material_specs.get(id(obj)),
                    hidden=hidden,
                    face_layer_handles=object_face_layer_handles.get(id(obj)),
                )
            for inst_name, child_key, m3, trans, layer, hidden in plan["instances"]:
                db.add_instance(
                    def_handles[child_key],
                    name=inst_name,
                    translation=trans,
                    matrix3x3=m3,
                    layer=layer_handle_by_label.get(layer),
                    hidden=hidden,
                )
                stats["instances_written"] += 1
                stats["hidden_instances_written"] += int(hidden)
        def_handles[plan["key"]] = db
        stats["definitions_written"] += 1

    for obj, extracted, layer, hidden in root_leaves:
        _write_extracted_faces(
            builder,
            extracted,
            stats,
            layer_handle_by_label.get(layer),
            object_material_specs.get(id(obj)),
            hidden=hidden,
            face_layer_handles=object_face_layer_handles.get(id(obj)),
        )
    for inst_name, def_key, m3, trans, layer, hidden in root_instances:
        builder.add_instance(
            def_handles[def_key],
            name=inst_name,
            translation=trans,
            matrix3x3=m3,
            layer=layer_handle_by_label.get(layer),
            hidden=hidden,
        )
        stats["instances_written"] += 1
        stats["hidden_instances_written"] += int(hidden)

    stats["materials_written"] = sum(1 for v in material_handle_by_key.values() if v is not None)
    stats["layers_written"] = len(layer_handle_by_label)
    last_export_stats = stats

    _write_file(filename, builder.to_bytes())

    App.Console.PrintMessage(
        f"openskp export: {stats['definitions_written']} definitions, "
        f"{stats['instances_written']} instances, {stats['faces_written']} faces written, "
        f"{stats['faces_skipped']} skipped, {stats['objects_skipped']} objects skipped, "
        f"{stats['hidden_left_out']} hidden objects left out, "
        f"{stats['materials_written']} materials, {stats['layers_written']} layers "
        f"({stats['hidden_layers_written']} hidden)\n"
    )
    lost = _lost_on_export(stats)
    if lost:
        msg = f"{os.path.basename(filename)}: not everything was exported; left out: {', '.join(lost)}"
        stats["warnings"].append(msg)
        App.Console.PrintWarning(f"openskp export: {msg}\n")
