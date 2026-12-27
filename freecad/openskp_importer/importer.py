"""FreeCAD importer/exporter for native SketchUp (.skp) files, built on OpenSKP.

Reads a .skp file's raw parse output (planar faces/loops, not a
triangulated mesh) and builds real B-rep Part.Face/Part.Compound
geometry - matching FreeCAD's own CAD-kernel semantics far better than
importing a triangle soup would.

Instancing: a real building-scale file can place the same component
definition thousands of times (a stud, a bolt, a window). Building full
B-rep geometry from scratch for every PLACEMENT rather than every
UNIQUE definition is not just slower, it's a different complexity class
- confirmed on a real 5,554-instance/2,747-unique-definition production
file, where the naive approach required 358,198 individual Part.Face
constructions (each a real OCC geometric-kernel call) for what is
actually only 216,981 unique faces. Each unique definition's local-space
shape is built exactly once and cached; every placement after the first
is a cheap Shape.copy() + transformShape(), not a rebuild.

Coordinate/unit handling: SketchUp stores geometry in inches; FreeCAD's
native unit is millimetres, so every point is scaled by 25.4 once, at
the point where local-space faces are first built. SketchUp's own
instance-placement matrix is a flat 13-element [row-major 3x3
rotation/scale (9) + translation (3) + trailing scale scalar (1)] form
(see openskp#320; converted to/from 16-element column-major 4x4 matrices
when calling openskp.transforms). Only the translation component needs the
inches->mm scale factor applied when converting to a FreeCAD.Matrix; the
3x3 rotation/scale part is a dimensionless ratio, unaffected by units.

Non-uniform scale: every placed instance is applied via
Shape.transformShape(matrix, False, True) - that trailing `True` is
checkScale, and it matters. Without it, transformShape() silently falls
back to OCCT's similarity-only gp_Trsf transform, which cannot represent
non-uniform scale (different factors on different axes) and collapses
it to the geometric mean of the three instead - confirmed directly, not
theoretical: a real 2x/3x/0.5x placement came back a flat ~1.44x
(cube-root of 2*3*0.5) on every axis before this was found. checkScale
makes transformShape() detect that case and fall back to the general
(BRepBuilderAPI_GTransform) transform instead, which preserves
non-uniform scale exactly - same cost as before for the common case
(uniform scale, or rotation/translation only), only paying for the more
general math when a placement genuinely needs it. See
tests/test_import.py's check_nonuniform_scale() for the regression test
this was found and fixed against.

Loose edges (construction lines/structural framing - a light-gauge-steel
member is routinely drawn this way, not as a solid) come from openskp's
public openskp.loose_edge_runs(definition) - added specifically for this
addon, since the only place that grouping previously existed was inside
build_scene()/build_instanced_scene()'s internal, triangulated-mesh-only
output. Each run becomes its own Part.Wire in the same compound as the
faces (a definition can have both), built once per unique definition and
cached exactly like face geometry is. Found missing by testing this
importer against a real structural-framing file, the same gap already
found and fixed in the Blender addon (github.com/iamahsanmehmood/
blender-openskp) - studs/king studs/header jack studs drawn as loose
edges were silently invisible before this.

Arcs and circles: a loose-edge run that is exactly one whole arc or circle
(SketchUp keeps the exact arc beside its run of straight edges: openskp's
Definition.arcs) is imported as a real FreeCAD arc or circle, with a centre
and a radius, instead of the polyline (see _make_arc_edge). Faces keep their
polygon boundaries by default; with curved_surfaces=True (or FitCurvedSurfaces),
analytic circles and circular arcs bounding planar faces become real FreeCAD
circle/arc edges too (see _make_curved_loop_wire).

Component hierarchy (the default below 1,000 placed definitions; see _HierarchyImport):
one App::Part per component definition and one App::Link per placement, the way
SketchUp organises the model (freecad-openskp#5). Models that place 1,000 or more
definitions import in the merged layout automatically unless the user explicitly
chose the hierarchy via MergeOnImport=false or merge=False (#38); both layouts
show the same geometry.

Layers in the merged layout (SketchUp calls them "tags"): unlike materials, which fit onto
the existing single-compound design as one ViewObject.DiffuseColor per
face, a layer needs its own Part::Feature object to be independently
toggleable at all - FreeCAD has no per-face visibility mechanism the way
it has per-face color. So the import is split, one compound per distinct
layer actually used in the file (via _get_local_shape's layer buckets,
threaded down the same way as paint-inheritance: Instance.layer
overrides an inherited default the same way Instance.material_id does -
see model.py's docstrings for both). A layer switched off in the source
file's own Tags panel (model.layers' Layer.hidden, read straight off the
layer manager's own visibility byte for both legacy and modern files
alike) imports with that object's own ViewObject.Visibility already
False - one click to toggle back on, independent of every other layer.
Deliberately ignores a FACE's own individual layer override (Face.layer)
in favor of just the enclosing placement's layer - the common real-world
case is tagging a whole group/component, not individual faces within an
untagged one, and Face.layer has no public id->name lookup exposed by
openskp yet to resolve against anyway (same scope cut as materials'
layer-color fallback, see _resolve_face_color's own docstring).

Layer EXPORT is the clean inverse of this: each exported object's own
Label becomes its layer (see export()'s own docstring) - since import
already produces exactly one object per layer with Label set to the
real layer name, re-exporting an unmodified, just-imported set of layer
objects reproduces the same tags exactly, verified directly on a real
production file (see tests/test_export.py and the README)."""
from __future__ import annotations

import contextlib
import importlib
import importlib.metadata
import importlib.util
import logging
import math
import os
import re
import sys
import time

import FreeCAD as App
import Part

from .textures import (
    INCH_TO_MM,
    _ACTIVE_IMPORT_TEX_CTX_BY_DOC,
    _DEFAULT_FACE_RGBA,
    _build_face_uv_record,
    _create_geometry_object,
    _doc_uid,
    _finalize_import_texture_store,
    _has_active_transaction,
    _material_rgba,
    _prepare_model_textures,
    _reorient_uv_record_for_face,
    _set_face_metadata_properties,
    _transform_uv_records,
)

# Captured before this module defines its own `open()` below (FreeCAD's
# own import-module contract requires that exact name) - export() needs
# the real builtin to write the output file, not FreeCAD's file-open
# handler this module itself becomes.
_real_open = open

translate = App.Qt.translate
QT_TRANSLATE_NOOP = App.Qt.QT_TRANSLATE_NOOP

IDENTITY_13 = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]

MIN_OPENSKP_VERSION = (1, 10, 0)

MIN_OPENSKP_VERSION_STR = ".".join(str(part) for part in MIN_OPENSKP_VERSION)

_OPENSKP_LOAD_ERROR = None

_REPORTED_OPENSKP_ERROR_AT_IMPORT = False

def _parse_version_tuple(version_str):
    """Parses leading integer components from a PEP 440 version string
    (e.g. ``'1.8.0'`` -> ``(1, 8, 0)``). Returns ``None`` when empty,
    ``'0.0.0+unknown'``, or unparseable."""
    if not isinstance(version_str, str):
        return None
    text = version_str.strip()
    if not text or text == "0.0.0+unknown":
        return None
    match = re.match(r"^(\d+(?:\.\d+)*)", text)
    if not match:
        return None
    parts = tuple(int(p) for p in match.group(1).split("."))
    while len(parts) < len(MIN_OPENSKP_VERSION):
        parts += (0,)
    return parts

def _format_missing_dependencies_message(missing_pkgs):
    """Builds a single user-facing install message for missing Python packages (#62)."""
    ordered = []
    for pkg in missing_pkgs:
        if pkg and pkg not in ordered:
            ordered.append(pkg)
    if not ordered:
        ordered = ["openskp"]

    if ordered == ["defusedxml"]:
        return (
            "OpenSKP requires the 'defusedxml' Python package, which is "
            "not installed in FreeCAD's Python environment. Install this add-on via "
            "FreeCAD's Addon Manager so dependencies are installed automatically, or "
            "install it manually with: pip install defusedxml "
            "(on Debian/Ubuntu system FreeCAD packages: sudo apt install python3-defusedxml)."
        )
    if ordered == ["openskp"]:
        return (
            f"OpenSKP requires the 'openskp' Python package "
            f"(version >= {MIN_OPENSKP_VERSION_STR}), which is not installed in "
            "FreeCAD's Python environment. Install this add-on via FreeCAD's Addon "
            "Manager so dependencies are installed automatically, or install it manually "
            f'into FreeCAD\'s Python with: pip install "openskp>={MIN_OPENSKP_VERSION_STR}".'
        )
    if ordered == ["numpy"]:
        return (
            "OpenSKP requires the 'numpy' Python package, which is "
            "not installed in FreeCAD's Python environment. Install this add-on via "
            "FreeCAD's Addon Manager so dependencies are installed automatically, or "
            "install it manually with: pip install numpy "
            "(on Debian/Ubuntu system FreeCAD packages: sudo apt install python3-numpy)."
        )

    labels = [
        f"openskp>={MIN_OPENSKP_VERSION_STR}" if pkg == "openskp" else pkg
        for pkg in ordered
    ]
    pip_pkgs = [
        f'"openskp>={MIN_OPENSKP_VERSION_STR}"' if pkg == "openskp" else pkg
        for pkg in ordered
    ]
    apt_hint = ""
    if "defusedxml" in ordered:
        apt_hint = " (on Debian/Ubuntu system FreeCAD packages: sudo apt install python3-defusedxml)"
    return (
        f"OpenSKP is missing required Python package(s) ({', '.join(labels)}) "
        "in FreeCAD's Python environment. Install this add-on via FreeCAD's Addon Manager "
        "so dependencies are installed automatically, or install them manually into "
        f"FreeCAD's Python with: pip install {' '.join(pip_pkgs)}{apt_hint}."
    )

def _format_old_openskp_message(found_version):
    """Builds a single user-facing upgrade message when openskp is too old."""
    if found_version and found_version != "0.0.0+unknown":
        found_desc = f"version {found_version} is installed"
    else:
        found_desc = "the installed openskp version could not be determined"
    return (
        f"OpenSKP requires openskp>={MIN_OPENSKP_VERSION_STR}, "
        f"but {found_desc}. To update it: Tools > Addon Manager, the gear button, "
        "Open Python Dependencies, Update All, then restart FreeCAD. Without the "
        "Addon Manager, run with FreeCAD's own Python: "
        f'pip install --upgrade "openskp>={MIN_OPENSKP_VERSION_STR}".'
    )

def _load_openskp():
    """Imports ``openskp`` and checks its required dependencies and minimum
    version. Returns ``(module, None)`` on success or ``(None, error_message)``
    on failure so callers can report one clear error without a traceback (#62)."""
    mod = sys.modules.get("openskp")
    if mod is None:
        missing = []
        for dep_name in ("defusedxml", "numpy"):
            try:
                importlib.import_module(dep_name)
            except ModuleNotFoundError as exc:
                missing.append((exc.name or dep_name).split(".")[0])
            except ImportError as exc:
                return None, (
                    f"OpenSKP failed to import required package '{dep_name}' "
                    f"({exc}). Reinstall it via FreeCAD's Addon Manager or pip."
                )

        if missing:
            if "openskp" in sys.modules:
                if sys.modules["openskp"] is None:
                    missing.insert(0, "openskp")
            else:
                try:
                    if importlib.util.find_spec("openskp") is None:
                        missing.insert(0, "openskp")
                except (ImportError, ValueError):
                    missing.insert(0, "openskp")
            return None, _format_missing_dependencies_message(missing)

        try:
            mod = importlib.import_module("openskp")
        except ModuleNotFoundError as exc:
            pkg = (exc.name or "openskp").split(".")[0]
            return None, _format_missing_dependencies_message([pkg])
        except ImportError as exc:
            return None, (
                f"OpenSKP failed to import 'openskp' ({exc}). "
                "Reinstall it via FreeCAD's Addon Manager or run: "
                f'pip install "openskp>={MIN_OPENSKP_VERSION_STR}".'
            )

    raw_ver = getattr(mod, "__version__", None)
    parsed = _parse_version_tuple(raw_ver)
    if parsed is None:
        try:
            meta_ver = importlib.metadata.version("openskp")
        except importlib.metadata.PackageNotFoundError:
            meta_ver = None
        if meta_ver:
            raw_ver = meta_ver
            parsed = _parse_version_tuple(meta_ver)

    if parsed is None or parsed < MIN_OPENSKP_VERSION:
        return None, _format_old_openskp_message(raw_ver)

    return mod, None

def _require_openskp():
    """Returns the validated ``openskp`` module or raises ``ImportError`` with
    one clear installation/upgrade message."""
    global openskp, _OPENSKP_LOAD_ERROR
    mod, err = _load_openskp()
    openskp = mod
    _OPENSKP_LOAD_ERROR = err
    if err is not None:
        raise ImportError(err)
    return mod

def _ensure_openskp_for_command():
    """Validates ``openskp`` for FreeCAD's File > Open / Import / Export entry
    points, printing one clear message via ``App.Console.PrintError`` and
    returning ``None`` instead of raising a traceback (#62)."""
    global _REPORTED_OPENSKP_ERROR_AT_IMPORT
    prev_err = _OPENSKP_LOAD_ERROR
    try:
        mod = _require_openskp()
        _REPORTED_OPENSKP_ERROR_AT_IMPORT = False
        return mod
    except ImportError as exc:
        msg = str(exc)
        if _REPORTED_OPENSKP_ERROR_AT_IMPORT and msg == prev_err:
            # Already reported once when FreeCAD imported this module right
            # before invoking open()/insert()/export(); clear the flag so a
            # repeat invocation in the same session still reports the error.
            _REPORTED_OPENSKP_ERROR_AT_IMPORT = False
        else:
            App.Console.PrintError(f"openskp: {msg}\n")
        return None

openskp, _OPENSKP_LOAD_ERROR = _load_openskp()
if _OPENSKP_LOAD_ERROR is not None:
    App.Console.PrintError(f"openskp: {_OPENSKP_LOAD_ERROR}\n")
    _REPORTED_OPENSKP_ERROR_AT_IMPORT = True

def _m13_to_m16(m13):
    """Converts a 13-element row-major SketchUp instance matrix (with trailing
    scale factor at index 12) into the 16-element column-major 4x4 matrix
    accepted by public ``openskp.transforms``."""
    s = m13[12] if len(m13) > 12 else 1.0
    m = [v * s for v in m13[:12]] if s != 1.0 else m13[:12]
    return [
        m[0], m[3], m[6], 0.0,
        m[1], m[4], m[7], 0.0,
        m[2], m[5], m[8], 0.0,
        m[9], m[10], m[11], 1.0,
    ]

def _m16_to_m13(m16):
    """Converts a 16-element column-major 4x4 affine matrix returned by
    ``openskp.transforms`` back to the 13-element row-major instance format."""
    return [
        m16[0], m16[4], m16[8],
        m16[1], m16[5], m16[9],
        m16[2], m16[6], m16[10],
        m16[12], m16[13], m16[14],
        1.0,
    ]

def _multiply_m13(parent, child):
    """Composes two 13-element SketchUp instance matrices using public
    ``openskp.transforms.multiply_matrices``."""
    from openskp.transforms import multiply_matrices

    if not parent:
        return _m16_to_m13(_m13_to_m16(child)) if child else child
    if not child:
        return _m16_to_m13(_m13_to_m16(parent))
    return _m16_to_m13(multiply_matrices(_m13_to_m16(parent), _m13_to_m16(child)))

def _is_type(obj, type_id):
    is_derived = getattr(obj, "isDerivedFrom", None)
    return bool(is_derived and is_derived(type_id))


def _to_freecad_matrix(m13):
    """13-element openskp instance matrix -> FreeCAD.Matrix (row-major
    4x4), scaling only the translation component to millimetres.

    Index 12 is a uniform scale SketchUp can keep in the transformation's
    homogeneous term instead of in the 3x3 (openskp#444): a point maps to
    ``s * (R p + t)``. It is folded into the other twelve values first, as
    openskp does itself; ignoring it placed such an instance 1/s times too
    big and 1/s times too far from its parent's origin."""
    s = m13[12] if len(m13) > 12 else 1.0
    if s != 1.0:
        m13 = [v * s for v in m13[:12]] + [1.0]
    return App.Matrix(
        m13[0], m13[1], m13[2], m13[9] * INCH_TO_MM,
        m13[3], m13[4], m13[5], m13[10] * INCH_TO_MM,
        m13[6], m13[7], m13[8], m13[11] * INCH_TO_MM,
        0.0, 0.0, 0.0, 1.0,
    )

def _loop_points(definition, loop):
    pts = []
    for edge_id, sign in loop:
        edge = definition.edges.get(edge_id)
        if edge is None:
            return None
        vid = edge.v1_id if sign >= 0 else edge.v2_id
        v = definition.vertices.get(vid)
        if v is None:
            return None
        pts.append((v.x * INCH_TO_MM, v.y * INCH_TO_MM, v.z * INCH_TO_MM))
    return pts

def _make_wire(points_mm):
    vecs = [App.Vector(*p) for p in points_mm]
    if len(vecs) < 3:
        return None
    if vecs[0] != vecs[-1]:
        vecs.append(vecs[0])
    try:
        return Part.makePolygon(vecs)
    except Exception:
        return None

def _make_loose_edge_wire(points_mm, closed):
    """Builds one loose-edge run's wire in the definition's own LOCAL
    space - a plain open or closed polyline, never auto-closed the way
    _make_wire() forces a face loop closed, since an open structural
    member (a stud running from A to B) must stay open, not become a
    closed triangle back to its own start."""
    vecs = [App.Vector(*p) for p in points_mm]
    if len(vecs) < 2:
        return None
    if closed and len(vecs) > 2 and vecs[0] != vecs[-1]:
        vecs.append(vecs[0])
    try:
        return Part.makePolygon(vecs)
    except Exception:
        return None

def _circle_arc_params(arc):
    """Validates an openskp ``ArcCurve`` as a true circular arc (not a
    non-uniformly scaled ellipse) and returns ``(center, ax, ay, normal,
    radius)`` in millimetres, with ``normal`` a unit ``App.Vector``, or
    ``None``."""
    cx, cy, cz = (c * INCH_TO_MM for c in arc.center)
    ax = [c * INCH_TO_MM for c in arc.x_axis]
    ay = [c * INCH_TO_MM for c in arc.y_axis]
    radius = math.sqrt(sum(c * c for c in ax))
    if radius <= 0.0:
        return None
    dot = sum(a * b for a, b in zip(ax, ay, strict=True))
    if abs(math.sqrt(sum(c * c for c in ay)) - radius) > 1e-6 * radius or abs(dot) > 1e-6 * radius * radius:
        return None  # an ellipse (a non-uniformly scaled arc), not a circle
    normal = App.Vector(
        ax[1] * ay[2] - ax[2] * ay[1],
        ax[2] * ay[0] - ax[0] * ay[2],
        ax[0] * ay[1] - ax[1] * ay[0],
    )
    if normal.Length == 0.0:
        return None
    normal.normalize()
    return App.Vector(cx, cy, cz), ax, ay, normal, radius

def _make_arc_edge(definition, edge_ids):
    """Builds a real FreeCAD arc (or circle) for one loose-edge run that is
    exactly one whole arc curve of SketchUp's, in the definition's local
    space, or returns ``None`` so the caller keeps the polyline.

    SketchUp stores an arc or circle as a run of straight edges *and* as the
    exact arc (centre, axes, start and end angle: openskp's
    ``Definition.arcs``, keyed by the edges' ``curve_id``), so a circle drawn
    in SketchUp can arrive in FreeCAD as a circle with a centre and a radius
    rather than as a 24-sided polygon. Only a run that is the *whole* curve
    qualifies (a curve some of whose edges bound a face has no single arc
    to state), and only a true circle: an arc scaled non-uniformly is an
    ellipse, which stays a polyline here.

    The arc is built from three points on the curve rather than from angles,
    because FreeCAD measures a Part.Circle's angles from an x direction it
    picks itself, which would not be SketchUp's.
    """
    arcs = getattr(definition, "arcs", None)
    if not arcs:
        return None
    curve_ids = {definition.edges[e].curve_id for e in edge_ids if e in definition.edges}
    if len(curve_ids) != 1:
        return None
    curve_id = next(iter(curve_ids))
    arc = arcs.get(curve_id)
    if arc is None:
        return None
    all_edges = getattr(definition, "all_edges", definition.edges)
    if sum(1 for e in all_edges.values() if e.curve_id == curve_id) != len(edge_ids):
        return None

    params = _circle_arc_params(arc)
    if params is None:
        return None
    center, ax, ay, normal, radius = params

    def point(t):
        return App.Vector(
            center.x + math.cos(t) * ax[0] + math.sin(t) * ay[0],
            center.y + math.cos(t) * ax[1] + math.sin(t) * ay[1],
            center.z + math.cos(t) * ax[2] + math.sin(t) * ay[2],
        )

    try:
        if arc.is_full_circle:
            return Part.Circle(center, normal, radius).toShape()
        t0, t1 = arc.start_angle, arc.end_angle
        return Part.Arc(point(t0), point((t0 + t1) / 2.0), point(t1)).toShape()
    except Exception:
        return None

def _resolve_face_color(face, model, inherited_material_id):
    """A face's effective display color: its own front material if
    painted directly, else whatever material an ancestor group/component
    instance painted itself with (`inherited_material_id`, threaded down
    through _get_local_shape the same way SketchUp itself resolves an
    unpainted face's color), else a neutral default.

    Deliberately front-material only (back_material_id is ignored) and
    deliberately skips Color-by-Tag per-face layer colours: the vast majority
    of painted real files resolve through material_id long before a tag-colour
    fallback would matter - a documented scope cut matching the solid-colour
    import design.
    """
    mat_id = face.material_id if face.material_id is not None else inherited_material_id
    if mat_id is None:
        return _DEFAULT_FACE_RGBA
    mat = model.materials_by_id.get(mat_id)
    if mat is None:
        return _DEFAULT_FACE_RGBA
    return _material_rgba(mat)

def _resolve_face_material_name(face, model, inherited_material_id):
    """SketchUp name of a face's effective front material, or ``""`` when
    unpainted or unnamed (matches ``_resolve_face_color``'s inheritance)."""
    face_mat_id = getattr(face, "material_id", None)
    mat_id = face_mat_id if face_mat_id is not None else inherited_material_id
    if mat_id is None:
        return ""
    mats_by_id = getattr(model, "materials_by_id", None) or {}
    mat = mats_by_id.get(mat_id)
    mat_name = getattr(mat, "name", None) if mat is not None else None
    if not mat_name:
        return ""
    return str(mat_name)

def _resolve_face_tag(face, layer_id_to_name):
    """A face's own explicit SketchUp tag name, or ``""`` when it is on the
    default tag (``None``, ``0``, or ``"Layer0"``)."""
    explicit = getattr(face, "layer_name", None)
    if isinstance(explicit, str):
        return "" if (not explicit or explicit == "Layer0") else explicit
    raw_layer = getattr(face, "layer", None)
    if raw_layer is None or raw_layer == 0 or raw_layer == "":
        return ""
    if isinstance(raw_layer, str):
        return "" if raw_layer == "Layer0" else raw_layer
    name = (layer_id_to_name or {}).get(raw_layer, "")
    return "" if (not name or name == "Layer0") else name

def _nonplanar_triangles(points):
    """Triangulate a simple nonplanar loop, retaining its exact 3-D vertices.

    Project only to choose diagonals. Dependency-free ear clipping handles
    concave outlines too; a triangle fan would incorrectly fill their notches.
    Return None for planar, degenerate or self-intersecting input. Faces with
    holes are handled by the caller, never by dropping their inner loops.
    """
    if len(points) < 4:
        return None
    vectors = [App.Vector(*p) for p in points]
    origin = sum(vectors, App.Vector()) / len(vectors)
    relative = [p - origin for p in vectors]
    normal = App.Vector()
    for a, b in zip(relative, relative[1:] + relative[:1], strict=True):
        normal += a.cross(b)
    if normal.Length == 0:
        return None
    normal.normalize()
    deviation = max(abs(p.dot(normal)) for p in relative)
    if deviation <= 1e-7:  # mm; do not reinterpret other face-construction errors
        return None

    # Drop the dominant normal axis and normalize the projection for stable
    # predicates, including components far from their local origin.
    axis = max(range(3), key=lambda i: abs(normal[i]))
    coords = [tuple(p[i] for i in range(3) if i != axis) for p in relative]
    scale = max(max(p[i] for p in coords) - min(p[i] for p in coords) for i in (0, 1))
    if scale == 0:
        return None
    coords = [(x / scale, y / scale) for x, y in coords]
    eps = 1e-12

    def cross(a, b, c):
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])

    def on_segment(a, b, p):
        return (
            min(a[0], b[0]) - eps <= p[0] <= max(a[0], b[0]) + eps
            and min(a[1], b[1]) - eps <= p[1] <= max(a[1], b[1]) + eps
        )

    def intersect(a, b, c, d):
        ab_c, ab_d = cross(a, b, c), cross(a, b, d)
        cd_a, cd_b = cross(c, d, a), cross(c, d, b)
        opposite_ab = ab_c > eps and ab_d < -eps or ab_c < -eps and ab_d > eps
        opposite_cd = cd_a > eps and cd_b < -eps or cd_a < -eps and cd_b > eps
        if opposite_ab and opposite_cd:
            return True
        return any(
            abs(value) <= eps and on_segment(start, end, point)
            for value, start, end, point in (
                (ab_c, a, b, c), (ab_d, a, b, d),
                (cd_a, c, d, a), (cd_b, c, d, b),
            )
        )

    count = len(coords)
    for i in range(count):
        a, b = coords[i], coords[(i + 1) % count]
        if (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 <= eps ** 2:
            return None
        for j in range(i + 1, count):
            if j == i + 1 or (i == 0 and j == count - 1):
                continue
            if intersect(a, b, coords[j], coords[(j + 1) % count]):
                return None
    area2 = sum(
        a[0] * b[1] - b[0] * a[1]
        for a, b in zip(coords, coords[1:] + coords[:1], strict=True)
    )
    if abs(area2) <= eps:
        return None
    winding = 1 if area2 > 0 else -1

    def point_in_triangle(point, a, b, c):
        return all(
            winding * cross(start, end, point) >= -eps
            for start, end in ((a, b), (b, c), (c, a))
        )

    remaining = list(range(count))
    triangles = []
    while len(remaining) > 3:
        for offset, current in enumerate(remaining):
            previous = remaining[offset - 1]
            following = remaining[(offset + 1) % len(remaining)]
            a, b, c = coords[previous], coords[current], coords[following]
            if winding * cross(a, b, c) <= eps:
                continue
            # Include triangle boundaries here: a diagonal must not skip over
            # another boundary vertex, including collinear vertices.
            if any(
                point_in_triangle(coords[index], a, b, c)
                for index in remaining
                if index not in (previous, current, following)
            ):
                continue
            triangles.append((previous, current, following))
            remaining.pop(offset)
            break
        else:
            return None
    if winding * cross(*(coords[i] for i in remaining)) <= eps:
        return None
    triangles.append(tuple(remaining))
    return triangles

def _make_curved_loop_wire(definition, loop, pts, curve_edge_counts):
    """Builds a planar boundary ``Part.Wire`` replacing any complete circular
    ``ArcCurve`` in ``loop`` with a true ``Part.Circle`` or ``Part.Arc`` edge
    (#18), returning ``(wire, arc_count)`` or ``None`` when ``loop`` contains
    no replaceable circular arcs (or if curve/wire construction fails).

    A full-circle loop's axis is oriented to match ``loop``'s own Newell
    winding rather than ``arc.normal`` directly, so inner hole loops keep
    their opposite (clockwise) winding when ``Part.Face(wires)`` adds them to
    the outer wire.
    """
    arcs = getattr(definition, "arcs", None)
    if not arcs or len(loop) < 3:
        return None
    directed = []
    for edge_id, sign in loop:
        edge = definition.edges.get(edge_id)
        if edge is None:
            return None
        v_start = edge.v1_id if sign >= 0 else edge.v2_id
        v_end = edge.v2_id if sign >= 0 else edge.v1_id
        if v_start not in definition.vertices or v_end not in definition.vertices:
            return None
        directed.append((edge, v_start, v_end))
    for i in range(len(directed)):
        if directed[i][2] != directed[(i + 1) % len(directed)][1]:
            return None

    vecs = [App.Vector(*p) for p in pts]
    origin = sum(vecs, App.Vector()) / len(vecs)
    rel = [p - origin for p in vecs]
    loop_normal = App.Vector()
    for a, b in zip(rel, rel[1:] + rel[:1], strict=True):
        loop_normal += a.cross(b)
    if loop_normal.Length <= 1e-12:
        return None
    loop_normal.normalize()
    if max(abs(p.dot(loop_normal)) for p in rel) > 1e-4:
        return None

    first_cid = directed[0][0].curve_id
    if (
        first_cid is not None
        and all(e.curve_id == first_cid for e, _, _ in directed)
        and len(directed) == curve_edge_counts.get(first_cid, 0)
    ):
        arc = arcs.get(first_cid)
        if arc is not None and arc.is_full_circle:
            params = _circle_arc_params(arc)
            if params is not None:
                center, _ax, _ay, normal, radius = params
                plane_tol = max(1e-4, 1e-3 * radius)
                if (
                    abs(abs(normal.dot(loop_normal)) - 1.0) <= 1e-4
                    and all(
                        abs((p - center).Length - radius) <= 1e-3 * radius
                        and abs((p - center).dot(normal)) <= plane_tol
                        for p in vecs
                    )
                ):
                    axis = normal if normal.dot(loop_normal) >= 0.0 else -normal
                    try:
                        wire = Part.Wire([Part.Circle(center, axis, radius).toShape()])
                        if wire.isClosed() and wire.isValid():
                            return wire, 1
                    except Exception:
                        return None
        return None

    if directed[0][0].curve_id is not None and directed[0][0].curve_id == directed[-1][0].curve_id:
        for k in range(1, len(directed)):
            if directed[k][0].curve_id != directed[0][0].curve_id:
                directed = directed[k:] + directed[:k]
                vecs = vecs[k:] + vecs[:k]
                break

    runs = []
    for (edge, vs, ve), p_start in zip(directed, vecs, strict=True):
        cid = edge.curve_id
        if cid is not None and runs and runs[-1][0] == cid:
            runs[-1][1].append((edge, vs, ve, p_start))
        else:
            runs.append((cid, [(edge, vs, ve, p_start)]))

    seen_cids = set()
    repeated_cids = set()
    for cid, _items in runs:
        if cid is not None:
            if cid in seen_cids:
                repeated_cids.add(cid)
            seen_cids.add(cid)

    wire_edges = []
    arc_count = 0
    try:
        for cid, items in runs:
            built_arc = None
            if (
                cid is not None
                and cid not in repeated_cids
                and len(items) >= 2
                and len(items) == curve_edge_counts.get(cid, 0)
            ):
                arc = arcs.get(cid)
                if arc is not None and not arc.is_full_circle:
                    params = _circle_arc_params(arc)
                    if params is not None:
                        center, ax, ay, normal, radius = params
                        end_v = definition.vertices[items[-1][2]]
                        p_end = App.Vector(end_v.x * INCH_TO_MM, end_v.y * INCH_TO_MM, end_v.z * INCH_TO_MM)
                        run_pts = [it[3] for it in items] + [p_end]
                        plane_tol = max(1e-4, 1e-3 * radius)
                        if (
                            abs(abs(normal.dot(loop_normal)) - 1.0) <= 1e-4
                            and all(
                                abs((p - center).Length - radius) <= 1e-3 * radius
                                and abs((p - center).dot(normal)) <= plane_tol
                                for p in run_pts
                            )
                        ):
                            t_mid = 0.5 * (arc.start_angle + arc.end_angle)
                            p_mid = App.Vector(
                                center.x + math.cos(t_mid) * ax[0] + math.sin(t_mid) * ay[0],
                                center.y + math.cos(t_mid) * ax[1] + math.sin(t_mid) * ay[1],
                                center.z + math.cos(t_mid) * ax[2] + math.sin(t_mid) * ay[2],
                            )
                            p_start = items[0][3]
                            if (
                                (p_end - p_start).Length > 1e-6
                                and (p_mid - p_start).Length > 1e-6
                                and (p_end - p_mid).Length > 1e-6
                            ):
                                built_arc = Part.Arc(p_start, p_mid, p_end).toShape()
            if built_arc is not None:
                wire_edges.append(built_arc)
                arc_count += 1
            else:
                for _edge, _vs, ve_id, p_s in items:
                    ve = definition.vertices[ve_id]
                    p_e = App.Vector(ve.x * INCH_TO_MM, ve.y * INCH_TO_MM, ve.z * INCH_TO_MM)
                    wire_edges.append(Part.makeLine(p_s, p_e))
        if arc_count == 0:
            return None
        wire = Part.Wire(wire_edges)
        if wire.isClosed() and wire.isValid():
            return wire, arc_count
    except Exception:
        return None
    return None

def _newell_normal(points_mm):
    """Unnormalised Newell normal of a closed polygon; its direction gives the
    polygon's winding (counter-clockwise around it)."""
    normal = App.Vector()
    count = len(points_mm)
    for i in range(count):
        a, b = points_mm[i], points_mm[(i + 1) % count]
        normal.x += (a[1] - b[1]) * (a[2] + b[2])
        normal.y += (a[2] - b[2]) * (a[0] + b[0])
        normal.z += (a[0] - b[0]) * (a[1] + b[1])
    return normal

def _make_face_shape(definition, face, curve_edge_counts=None, stats=None):
    """Builds one face's shape in the definition's own LOCAL space
    (no world transform applied - that happens once per placement,
    cheaply, via _to_freecad_matrix + transformShape). Returns one Face,
    a compound of planar triangles for a warped simple polygon, or None.
    """
    wires = []
    curved_wires = []
    curved_arc_count = 0
    loops = []
    outer_normal = None
    for index, loop in enumerate(face.loops):
        pts = _loop_points(definition, loop)
        if pts is None:
            return None
        if index == 0:
            outer_normal = _newell_normal(pts)
        elif outer_normal is not None and _newell_normal(pts).dot(outer_normal) > 0.0:
            # A hole has to wind opposite to the outer boundary, or Part.Face builds an
            # invalid face that draws the hole filled and the face around it missing.
            # SketchUp writes holes that way, but other writers may not; flip the loop
            # itself (not just its points) so the arc/circle path below stays consistent.
            loop = [(edge_id, -sign) for edge_id, sign in reversed(loop)]
            pts = _loop_points(definition, loop)
            if pts is None:
                return None
            if stats is not None:
                stats["holes_reoriented"] = stats.get("holes_reoriented", 0) + 1
        wire = _make_wire(pts)
        if wire is None:
            return None
        wires.append(wire)
        loops.append(pts)
        if curve_edge_counts:
            curved = _make_curved_loop_wire(definition, loop, pts, curve_edge_counts)
            if curved is not None:
                curved_wires.append(curved[0])
                curved_arc_count += curved[1]
            else:
                curved_wires.append(wire)
    if not wires:
        return None
    if curved_arc_count:
        try:
            curved_face = Part.Face(curved_wires)
            if curved_face.isValid() and curved_face.Area > 0:
                if stats is not None:
                    stats["face_arcs_built"] = stats.get("face_arcs_built", 0) + curved_arc_count
                return curved_face
        except Exception as exc:
            App.Console.PrintLog(f"openskp: curved-arc face build failed, falling back to polyline wire: {exc}\n")
    try:
        return Part.Face(wires)
    except Exception as exc:
        App.Console.PrintLog(f"openskp: planar Part.Face(wires) failed, falling back to triangulation: {exc}\n")
    # Preserve the existing handling of faces with holes. Triangulating such
    # boundaries needs a separate implementation; it is outside this fallback.
    if len(loops) != 1:
        try:
            outer_only = Part.Face([wires[0]])
        except Exception:
            return None
        if stats is not None:
            stats["faces_holes_filled"] = stats.get("faces_holes_filled", 0) + 1
        return outer_only
    # A single SketchUp polygon can be slightly warped. Split it into planar
    # triangles instead of dropping it or moving shared boundary vertices.
    # _make_wire closes a polygon from its start vertices. Before repairing a
    # rejected face, ensure that this does not bridge missing source segments.
    loop = face.loops[0]
    for (edge_id, sign), (next_id, next_sign) in zip(loop, loop[1:] + loop[:1], strict=True):
        edge, following = definition.edges[edge_id], definition.edges[next_id]
        end = edge.v2_id if sign >= 0 else edge.v1_id
        start = following.v1_id if next_sign >= 0 else following.v2_id
        if end != start:
            return None
    indices = _nonplanar_triangles(loops[0])
    if indices is None:
        return None
    triangles = []
    try:
        for triangle in indices:
            shape = Part.Face(_make_wire([loops[0][i] for i in triangle]))
            if not shape.isValid() or shape.Area <= 0:
                return None
            triangles.append(shape)
    except Exception:
        return None
    App.Console.PrintLog(
        f"openskp: triangulated non-planar face {face.id} in "
        f"{definition.name or '(model root)'!r} into {len(triangles)} faces\n"
    )
    return Part.makeCompound(triangles)

_SEW_TOLERANCE_MM = 1e-4  # far below SketchUp's own vertex merge distance (~0.001 in)

def _face_key(face):
    c = face.CenterOfMass
    return (round(c.x, 4), round(c.y, 4), round(c.z, 4), round(face.Area, 4))

def _make_solids(faces, colors, stats, face_uvs=None, face_materials=None, face_tags=None):
    """Sews ``faces`` (one definition's own faces, with one RGBA each in
    ``colors``) and turns every closed shell into a solid (#21). Returns
    ``(shapes, colors)`` (and updates ``face_uvs``, ``face_materials``, and
    ``face_tags`` in place when given):
    the solids, then every face no closed shell
    took, as they were, with the colours in the order of the result's
    faces. Sewing rebuilds faces, so each colour follows its face by
    centre of mass and area; a face that matches nothing keeps the default
    colour."""
    if not faces:
        return [], []
    color_by_key = {}
    uv_by_key = {}
    mat_by_key = {}
    tag_by_key = {}
    indices_by_key = {}
    coms = []
    areas = []
    for idx, (face, rgba) in enumerate(zip(faces, colors, strict=True)):
        key = _face_key(face)
        color_by_key.setdefault(key, rgba)
        if face_uvs is not None and idx < len(face_uvs):
            uv_by_key.setdefault(key, face_uvs[idx])
        if face_materials is not None and idx < len(face_materials):
            mat_by_key.setdefault(key, face_materials[idx])
        if face_tags is not None and idx < len(face_tags):
            tag_by_key.setdefault(key, face_tags[idx])
        indices_by_key.setdefault(key, []).append(idx)
        coms.append(face.CenterOfMass)
        areas.append(face.Area)
    try:
        sewn = Part.makeCompound([f.copy() for f in faces])
        sewn.sewShape(_SEW_TOLERANCE_MM)
    except Exception:
        return faces, colors
    solids = []
    solid_face_colors = []
    solid_face_uvs = []
    solid_face_mats = []
    solid_face_tags = []
    used_indices = set()

    def _default_uv_rec():
        r, g, b, a = _DEFAULT_FACE_RGBA
        return [["s", round(r, 6), round(g, 6), round(b, 6), round(a, 6), None], None, 0, None]

    def _claim_source_face(sf):
        sf_key = _face_key(sf)
        for cand in indices_by_key.get(sf_key, ()):
            if cand not in used_indices:
                used_indices.add(cand)
                uv_r = _reorient_uv_record_for_face(face_uvs[cand], sf) if face_uvs is not None else None
                m_r = face_materials[cand] if (face_materials is not None and cand < len(face_materials)) else ""
                t_r = face_tags[cand] if (face_tags is not None and cand < len(face_tags)) else ""
                return colors[cand], uv_r, m_r, t_r
        sf_com = sf.CenterOfMass
        sf_area = sf.Area
        tol_pos = max(1e-2, 1e-4 * sf.BoundBox.DiagonalLength)
        best_idx = None
        best_err = float("inf")
        for cand in range(len(faces)):
            if cand in used_indices:
                continue
            tol_area = max(1e-2, 1e-4 * max(sf_area, areas[cand]))
            d_area = abs(sf_area - areas[cand])
            if d_area > tol_area:
                continue
            d_pos = (sf_com - coms[cand]).Length
            if d_pos > tol_pos:
                continue
            err = d_pos + d_area
            if err < best_err:
                best_err = err
                best_idx = cand
        if best_idx is not None:
            used_indices.add(best_idx)
            uv_r = _reorient_uv_record_for_face(face_uvs[best_idx], sf) if face_uvs is not None else None
            m_r = face_materials[best_idx] if (face_materials is not None and best_idx < len(face_materials)) else ""
            t_r = face_tags[best_idx] if (face_tags is not None and best_idx < len(face_tags)) else ""
            return colors[best_idx], uv_r, m_r, t_r
        fallback_uv = (
            _reorient_uv_record_for_face(uv_by_key.get(sf_key, _default_uv_rec()), sf)
            if face_uvs is not None
            else None
        )
        return (
            color_by_key.get(sf_key, _DEFAULT_FACE_RGBA),
            fallback_uv,
            mat_by_key.get(sf_key, ""),
            tag_by_key.get(sf_key, ""),
        )

    for shell in sewn.Shells:
        if not shell.isClosed():
            continue
        solid = None
        try:
            cand_solid = Part.Solid(shell)
            if cand_solid.Volume < 0:
                cand_solid.reverse()
            if cand_solid.isValid() and cand_solid.Volume > 0:
                solid = cand_solid
        except Exception:
            solid = None
        if solid is None:
            continue
        solids.append(solid)
        for sf in solid.Faces:
            c_val, uv_val, m_val, t_val = _claim_source_face(sf)
            solid_face_colors.append(c_val)
            if face_uvs is not None:
                solid_face_uvs.append(uv_val)
            if face_materials is not None:
                solid_face_mats.append(m_val)
            if face_tags is not None:
                solid_face_tags.append(t_val)
    # A single self-closed curved face (such as a full Part.Sphere) has no
    # inter-face seam for sewShape() to wrap into sewn.Shells; promote its
    # 1-face closed shell directly.
    for idx, (face, rgba) in enumerate(zip(faces, colors, strict=True)):
        if idx in used_indices or isinstance(face.Surface, Part.Plane):
            continue
        closed_solid = None
        try:
            sh = Part.Shell([face.copy()])
            if sh.isClosed():
                cand_solid = Part.Solid(sh)
                if cand_solid.Volume < 0:
                    cand_solid.reverse()
                if cand_solid.isValid() and cand_solid.Volume > 0:
                    closed_solid = cand_solid
        except Exception:
            closed_solid = None
        if closed_solid is not None:
            solids.append(closed_solid)
            solid_face_colors.append(rgba)
            if face_uvs is not None:
                solid_face_uvs.append(_reorient_uv_record_for_face(face_uvs[idx], closed_solid.Faces[0]))
            if face_materials is not None:
                solid_face_mats.append(face_materials[idx] if idx < len(face_materials) else "")
            if face_tags is not None:
                solid_face_tags.append(face_tags[idx] if idx < len(face_tags) else "")
            used_indices.add(idx)
    if not solids:
        stats["faces_left_open"] = stats.get("faces_left_open", 0) + len(faces)
        return faces, colors
    out_shapes = list(solids)
    out_colors = list(solid_face_colors)
    out_uvs = list(solid_face_uvs) if face_uvs is not None else None
    out_mats = list(solid_face_mats) if face_materials is not None else None
    out_tags = list(solid_face_tags) if face_tags is not None else None
    for idx, (face, rgba) in enumerate(zip(faces, colors, strict=True)):
        if idx not in used_indices:
            out_shapes.append(face)
            out_colors.append(rgba)
            if out_uvs is not None:
                out_uvs.append(face_uvs[idx])
            if out_mats is not None:
                out_mats.append(face_materials[idx] if idx < len(face_materials) else "")
            if out_tags is not None:
                out_tags.append(face_tags[idx] if idx < len(face_tags) else "")
            stats["faces_left_open"] = stats.get("faces_left_open", 0) + 1
    if out_uvs is not None:
        face_uvs[:] = out_uvs
    if out_mats is not None:
        face_materials[:] = out_mats
    if out_tags is not None:
        face_tags[:] = out_tags
    stats["solids_built"] = stats.get("solids_built", 0) + len(solids)
    return out_shapes, out_colors

def _arc_point_mm(center, ax, ay, angle):
    return App.Vector(
        center.x + math.cos(angle) * ax[0] + math.sin(angle) * ay[0],
        center.y + math.cos(angle) * ax[1] + math.sin(angle) * ay[1],
        center.z + math.cos(angle) * ax[2] + math.sin(angle) * ay[2],
    )

def _group_smooth_faces(definition, model, inherited_material_id, tex_ctx=None):
    """Groups faces joined by soft or smooth edges (and sharing the same
    resolved display colour, since FreeCAD stores one DiffuseColor per face)
    into candidate curved-surface components (#18). Returns
    ``(candidate_groups, edge_faces)`` where each entry of ``candidate_groups``
    is ``(faces_list, rgba)`` with ``len(faces_list) >= 2``."""
    faces_by_id = definition.faces
    if len(faces_by_id) < 2:
        return [], {}
    colors_by_id = {
        fid: _resolve_face_color(face, model, inherited_material_id)
        for fid, face in faces_by_id.items()
    }
    tex_sig_by_id = None
    if tex_ctx is not None:
        mat_to_key = tex_ctx["mat_id_to_key"]
        projs = tex_ctx["face_projections"]
        tex_sig_by_id = {}
        for fid, face in faces_by_id.items():
            fm_id = face.material_id if face.material_id is not None else inherited_material_id
            bm_id = face.back_material_id if face.back_material_id is not None else inherited_material_id
            fk = mat_to_key.get(fm_id)
            bk = mat_to_key.get(bm_id)
            fp_vec, bp_vec = projs.get(fid, (None, None))
            # Non-projected positioned per-facet UVs depend on each facet's own plane basis:
            # give each such facet a distinct token so it stays faceted with exact UVs.
            f_pos = ("pos", fid) if (fk is not None and face.uv_transform is not None and fp_vec is None) else (
                fp_vec, tuple(face.uv_transform) if face.uv_transform is not None else None
            )
            b_pos = ("pos", fid) if (bk is not None and face.uv_transform_back is not None and bp_vec is None) else (
                bp_vec, tuple(face.uv_transform_back) if face.uv_transform_back is not None else None
            )
            tex_sig_by_id[fid] = (fm_id, bm_id, fk, bk, f_pos, b_pos)

    edge_faces: dict = {}
    for fid, face in faces_by_id.items():
        for loop in face.loops:
            for eid, _sign in loop:
                fids = edge_faces.setdefault(eid, [])
                if not fids or fids[-1] != fid:
                    fids.append(fid)

    adj: dict = {fid: [] for fid in faces_by_id}
    for eid, fids in edge_faces.items():
        if len(fids) != 2:
            continue
        edge = definition.edges.get(eid)
        if edge is None or not (edge.soft or edge.smooth):
            continue
        f1, f2 = fids
        if f1 != f2 and colors_by_id[f1] == colors_by_id[f2]:
            if tex_sig_by_id is not None and tex_sig_by_id[f1] != tex_sig_by_id[f2]:
                continue
            adj[f1].append(f2)
            adj[f2].append(f1)

    visited = set()
    groups = []
    for fid in faces_by_id:
        if fid in visited or not adj[fid]:
            continue
        comp = []
        stack = [fid]
        visited.add(fid)
        while stack:
            cur = stack.pop()
            comp.append(faces_by_id[cur])
            for nxt in adj[cur]:
                if nxt not in visited:
                    visited.add(nxt)
                    stack.append(nxt)
        if len(comp) >= 2:
            groups.append((comp, colors_by_id[fid]))
    return groups, edge_faces

def _fit_cylinder_or_cone(definition, group_faces, curve_edge_counts):
    """Tries to recognise ``group_faces`` (a connected soft/smooth facet group)
    as a cylinder or a cone/frustum from SketchUp's analytic ``Definition.arcs``
    (#18). Returns ``("cylinder" | "cone", face_shape)`` or ``None``."""
    arcs = getattr(definition, "arcs", None)
    if not arcs or not curve_edge_counts:
        return None

    edge_use_count = {}
    face_loops_pts = []
    all_vids = set()
    for face in group_faces:
        if len(face.loops) != 1:
            return None
        pts = _loop_points(definition, face.loops[0])
        if pts is None or len(pts) < 3:
            return None
        face_loops_pts.append(pts)
        for eid, _sign in face.loops[0]:
            edge = definition.edges.get(eid)
            if edge is None:
                return None
            edge_use_count[eid] = edge_use_count.get(eid, 0) + 1
            all_vids.add(edge.v1_id)
            all_vids.add(edge.v2_id)

    if any(cnt > 2 for cnt in edge_use_count.values()):
        return None
    boundary_eids = [eid for eid, cnt in edge_use_count.items() if cnt == 1]
    if not boundary_eids:
        return None

    boundary_by_cid: dict = {}
    non_arc_eids = []
    for eid in boundary_eids:
        cid = definition.edges[eid].curve_id
        if cid is not None and cid in arcs:
            boundary_by_cid.setdefault(cid, []).append(eid)
        else:
            non_arc_eids.append(eid)

    arc_entries = []
    for cid, eids in boundary_by_cid.items():
        if len(eids) != curve_edge_counts.get(cid, 0):
            return None
        arc = arcs[cid]
        params = _circle_arc_params(arc)
        if params is None:
            return None
        arc_entries.append((cid, eids, arc, params))

    if len(arc_entries) == 2:
        (_cid1, _eids1, arc1, p1), (_cid2, _eids2, arc2, p2) = arc_entries
        c1, ax1, ay1, n1, r1 = p1
        c2, ax2, ay2, n2, r2 = p2
        if abs(abs(n1.dot(n2)) - 1.0) > 1e-4:
            return None
        delta = c2 - c1
        height = delta.Length
        r_max = max(r1, r2)
        if height <= 1e-4 or ((delta - n1 * delta.dot(n1)).Length > 1e-3 * r_max):
            return None
        axis_dir = App.Vector(delta.x / height, delta.y / height, delta.z / height)
        if abs(abs(axis_dir.dot(n1)) - 1.0) > 1e-4:
            return None

        if arc1.is_full_circle and arc2.is_full_circle:
            if non_arc_eids:
                return None
            is_full = True
            p1_s = p1_m = p1_e = None
        elif not arc1.is_full_circle and not arc2.is_full_circle:
            def rad_dir(pt):
                rv = (pt - c1) - axis_dir * (pt - c1).dot(axis_dir)
                if rv.Length <= 1e-9:
                    return None
                return App.Vector(rv.x / rv.Length, rv.y / rv.Length, rv.z / rv.Length)

            p1_s = _arc_point_mm(c1, ax1, ay1, arc1.start_angle)
            p1_m = _arc_point_mm(c1, ax1, ay1, 0.5 * (arc1.start_angle + arc1.end_angle))
            p1_e = _arc_point_mm(c1, ax1, ay1, arc1.end_angle)
            p2_s = _arc_point_mm(c2, ax2, ay2, arc2.start_angle)
            p2_m = _arc_point_mm(c2, ax2, ay2, 0.5 * (arc2.start_angle + arc2.end_angle))
            p2_e = _arc_point_mm(c2, ax2, ay2, arc2.end_angle)
            d1_s, d1_m, d1_e = rad_dir(p1_s), rad_dir(p1_m), rad_dir(p1_e)
            d2_s, d2_m, d2_e = rad_dir(p2_s), rad_dir(p2_m), rad_dir(p2_e)
            if None in (d1_s, d1_m, d1_e, d2_s, d2_m, d2_e):
                return None
            if d1_m.dot(d2_m) < 1.0 - 1e-4:
                return None
            if d1_s.dot(d2_s) >= 1.0 - 1e-4 and d1_e.dot(d2_e) >= 1.0 - 1e-4:
                gen_pairs = ((p1_s, p2_s), (p1_e, p2_e))
            elif d1_s.dot(d2_e) >= 1.0 - 1e-4 and d1_e.dot(d2_s) >= 1.0 - 1e-4:
                gen_pairs = ((p1_s, p2_e), (p1_e, p2_s))
            else:
                return None
            if not non_arc_eids:
                return None
            gen_tol = 1e-3 * max(r_max, height)
            for eid in non_arc_eids:
                e = definition.edges[eid]
                for vid in (e.v1_id, e.v2_id):
                    vv = definition.vertices[vid]
                    pt = App.Vector(vv.x * INCH_TO_MM, vv.y * INCH_TO_MM, vv.z * INCH_TO_MM)
                    on_gen = False
                    for ga, gb in gen_pairs:
                        seg = gb - ga
                        if seg.Length <= 1e-9:
                            continue
                        proj = max(0.0, min(1.0, (pt - ga).dot(seg) / (seg.Length ** 2)))
                        if (pt - (ga + seg * proj)).Length <= gen_tol:
                            on_gen = True
                            break
                    if not on_gen:
                        return None
            is_full = False
        else:
            return None
    elif len(arc_entries) == 1 and not non_arc_eids:
        # A pointed cone: one full circular base arc and a single axial apex.
        (_cid1, eids1, arc1, p1) = arc_entries[0]
        if not arc1.is_full_circle:
            return None
        c1, _ax1, _ay1, n1, r1 = p1
        r2 = 0.0
        r_max = r1
        base_vids = {definition.edges[eid].v1_id for eid in eids1} | {
            definition.edges[eid].v2_id for eid in eids1
        }
        off_vids = all_vids - base_vids
        if not off_vids:
            return None
        best_vid = max(
            off_vids,
            key=lambda vid: abs(
                (
                    App.Vector(
                        definition.vertices[vid].x * INCH_TO_MM,
                        definition.vertices[vid].y * INCH_TO_MM,
                        definition.vertices[vid].z * INCH_TO_MM,
                    )
                    - c1
                ).dot(n1)
            ),
        )
        va = definition.vertices[best_vid]
        c2 = App.Vector(va.x * INCH_TO_MM, va.y * INCH_TO_MM, va.z * INCH_TO_MM)
        delta = c2 - c1
        height = delta.Length
        if height <= 1e-4 or ((delta - n1 * delta.dot(n1)).Length > 1e-3 * r1):
            return None
        axis_dir = App.Vector(delta.x / height, delta.y / height, delta.z / height)
        is_full = True
        p1_s = p1_m = p1_e = None
    else:
        return None

    tol_r = 1e-3 * r_max
    tol_z = max(1e-4, 1e-3 * max(height, r_max))
    for vid in all_vids:
        vv = definition.vertices[vid]
        pt = App.Vector(vv.x * INCH_TO_MM, vv.y * INCH_TO_MM, vv.z * INCH_TO_MM)
        t = (pt - c1).dot(axis_dir)
        if t < -tol_z or t > height + tol_z:
            return None
        tc = max(0.0, min(height, t))
        r_exp = r1 + (r2 - r1) * (tc / height)
        rad_vec = (pt - c1) - axis_dir * t
        if abs(rad_vec.Length - r_exp) > tol_r:
            return None

    radial_dot_sum = 0.0
    facet_area_sum = 0.0
    facet_sign = 0
    for pts in face_loops_pts:
        vecs = [App.Vector(*p) for p in pts]
        centroid = sum(vecs, App.Vector()) / len(vecs)
        rel = [v - centroid for v in vecs]
        nf = App.Vector()
        for a, b in zip(rel, rel[1:] + rel[:1], strict=True):
            nf += a.cross(b)
        area_2 = nf.Length
        if area_2 <= 1e-12:
            return None
        facet_area_sum += 0.5 * area_2
        tc = max(0.0, min(height, (centroid - c1).dot(axis_dir)))
        r_exp_c = r1 + (r2 - r1) * (tc / height)
        rad_c = (centroid - c1) - axis_dir * (centroid - c1).dot(axis_dir)
        if r_exp_c > 1e-4 and rad_c.Length < 0.45 * r_exp_c:
            return None
        if rad_c.Length > 1e-9:
            dot = nf.dot(rad_c) / rad_c.Length
            s = 1 if dot > 0.0 else -1
            if facet_sign and s != facet_sign:
                return None
            facet_sign = s
            radial_dot_sum += dot

    if facet_sign == 0 or abs(radial_dot_sum) <= 1e-9:
        return None

    try:
        if r2 > 0.0 and abs(r1 - r2) <= min(1e-6 * r_max, 0.5 * _SEW_TOLERANCE_MM):
            kind = "cylinder"
            r = 0.5 * (r1 + r2)
            surf = Part.Cylinder(Part.Circle(c1, axis_dir, r))
            v_max = height
        else:
            kind = "cone"
            surf = Part.Cone(c1, c2, r1, r2)
            v_max = math.hypot(height, r2 - r1)

        if is_full:
            u_min, u_max = 0.0, 2.0 * math.pi
        else:
            two_pi = 2.0 * math.pi
            u_s, _ = surf.parameter(p1_s)
            u_m, _ = surf.parameter(p1_m)
            u_e, _ = surf.parameter(p1_e)
            du_sm = (u_m - u_s) % two_pi
            du_se = (u_e - u_s) % two_pi
            if 0.0 < du_sm < du_se:
                u_min, u_max = u_s, u_s + du_se
            else:
                du_es = (u_s - u_e) % two_pi
                u_min, u_max = u_e, u_e + du_es

        face_shape = surf.toShape(u_min, u_max, 0.0, v_max)
        u_mid = 0.5 * (u_min + u_max)
        v_mid = 0.5 * v_max
        n_built = face_shape.normalAt(u_mid, v_mid)
        pt_mid = surf.value(u_mid, v_mid)
        rad_mid = (pt_mid - c1) - axis_dir * (pt_mid - c1).dot(axis_dir)
        if n_built.dot(rad_mid) * facet_sign < 0.0:
            face_shape.reverse()
        if not face_shape.isValid() or face_shape.Area <= 0.0:
            return None
        if not (0.80 * face_shape.Area <= facet_area_sum <= 1.05 * face_shape.Area):
            return None
        return kind, face_shape
    except Exception:
        return None

def _solve_linear(mat, rhs):
    """Gaussian elimination with partial pivoting on a small dense n x n system;
    returns the solution list or ``None`` when singular."""
    n = len(rhs)
    aug = [list(mat[r]) + [rhs[r]] for r in range(n)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(aug[r][col]))
        if abs(aug[piv][col]) <= 1e-11:
            return None
        if piv != col:
            aug[col], aug[piv] = aug[piv], aug[col]
        inv_diag = 1.0 / aug[col][col]
        for j in range(col, n + 1):
            aug[col][j] *= inv_diag
        for r in range(n):
            if r == col:
                continue
            factor = aug[r][col]
            if factor != 0.0:
                for j in range(col, n + 1):
                    aug[r][j] -= factor * aug[col][j]
    return [aug[r][n] for r in range(n)]

def _fit_sphere_center_radius(points_xyz):
    """Fits ``(cx, cy, cz, radius)`` to 3-D points via coordinate-centred
    algebraic least squares followed by geometric Gauss-Newton refinement, or
    returns ``None`` when the point set is coplanar/degenerate."""
    n = len(points_xyz)
    if n < 8:
        return None
    mx = sum(p[0] for p in points_xyz) / n
    my = sum(p[1] for p in points_xyz) / n
    mz = sum(p[2] for p in points_xyz) / n
    scale = max(math.sqrt((p[0] - mx) ** 2 + (p[1] - my) ** 2 + (p[2] - mz) ** 2) for p in points_xyz)
    if scale <= 1e-4:
        return None

    ata = [[0.0] * 4 for _ in range(4)]
    atb = [0.0] * 4
    for x, y, z in points_xyz:
        qx, qy, qz = (x - mx) / scale, (y - my) / scale, (z - mz) / scale
        row = (2.0 * qx, 2.0 * qy, 2.0 * qz, 1.0)
        b = qx * qx + qy * qy + qz * qz
        for i in range(4):
            ri = row[i]
            atb[i] += ri * b
            for j in range(4):
                ata[i][j] += ri * row[j]

    sol = _solve_linear(ata, atb)
    if sol is None:
        return None
    sx, sy, sz, d = sol
    rho_sq = d + sx * sx + sy * sy + sz * sz
    if rho_sq <= 1e-12:
        return None
    cx = mx + scale * sx
    cy = my + scale * sy
    cz = mz + scale * sz
    radius = scale * math.sqrt(rho_sq)

    # Variable-projection Gauss-Newton refinement on geometric radial residuals.
    for _ in range(3):
        dists = []
        dirs = []
        ok = True
        for x, y, z in points_xyz:
            dx, dy, dz = x - cx, y - cy, z - cz
            dist = math.sqrt(dx * dx + dy * dy + dz * dz)
            if dist <= 1e-9:
                ok = False
                break
            dists.append(dist)
            dirs.append((dx / dist, dy / dist, dz / dist))
        if not ok:
            break
        r_mean = sum(dists) / n
        ux = sum(u[0] for u in dirs) / n
        uy = sum(u[1] for u in dirs) / n
        uz = sum(u[2] for u in dirs) / n
        jtj = [[0.0] * 3 for _ in range(3)]
        jtr = [0.0] * 3
        for dist, (dux, duy, duz) in zip(dists, dirs, strict=True):
            jx, jy, jz = dux - ux, duy - uy, duz - uz
            res = dist - r_mean
            jrow = (jx, jy, jz)
            for i in range(3):
                jtr[i] += jrow[i] * res
                for j in range(3):
                    jtj[i][j] += jrow[i] * jrow[j]
        step = _solve_linear(jtj, jtr)
        if step is None:
            break
        cx += step[0]
        cy += step[1]
        cz += step[2]
        radius = sum(
            math.sqrt((x - cx) ** 2 + (y - cy) ** 2 + (z - cz) ** 2) for x, y, z in points_xyz
        ) / n
        if step[0] ** 2 + step[1] ** 2 + step[2] ** 2 <= 1e-20 * radius * radius:
            break
    return cx, cy, cz, radius

def _fit_sphere(definition, group_faces, curve_edge_counts, edge_faces):
    """Tries to recognise ``group_faces`` as a full sphere, spherical cap/dome,
    or spherical band by algebraic/geometric fitting (#18: SketchUp stores no
    analytic sphere record). Returns a ``Part.Face`` backed by ``Part.Sphere``
    or ``None``."""
    if len(group_faces) < 6:
        return None
    edge_use_count = {}
    face_loops_pts = []
    all_vids = set()
    for face in group_faces:
        if len(face.loops) != 1:
            return None
        pts = _loop_points(definition, face.loops[0])
        if pts is None or len(pts) < 3:
            return None
        face_loops_pts.append(pts)
        for eid, _sign in face.loops[0]:
            edge = definition.edges.get(eid)
            if edge is None:
                return None
            edge_use_count[eid] = edge_use_count.get(eid, 0) + 1
            all_vids.add(edge.v1_id)
            all_vids.add(edge.v2_id)

    if len(all_vids) < 8 or any(cnt > 2 for cnt in edge_use_count.values()):
        return None

    pts_xyz = []
    for vid in sorted(all_vids):
        vv = definition.vertices.get(vid)
        if vv is None:
            return None
        pts_xyz.append((vv.x * INCH_TO_MM, vv.y * INCH_TO_MM, vv.z * INCH_TO_MM))

    est = _fit_sphere_center_radius(pts_xyz)
    if est is None:
        return None
    cx, cy, cz, radius = est
    if radius <= 1e-4:
        return None
    tol_r = 1e-3 * radius
    for x, y, z in pts_xyz:
        if abs(math.sqrt((x - cx) ** 2 + (y - cy) ** 2 + (z - cz) ** 2) - radius) > tol_r:
            return None

    center = App.Vector(cx, cy, cz)
    facet_area_sum = 0.0
    facet_sign = 0
    for pts in face_loops_pts:
        vecs = [App.Vector(*p) for p in pts]
        centroid = sum(vecs, App.Vector()) / len(vecs)
        rel = [v - centroid for v in vecs]
        nf = App.Vector()
        for a, b in zip(rel, rel[1:] + rel[:1], strict=True):
            nf += a.cross(b)
        area_2 = nf.Length
        if area_2 <= 1e-12:
            return None
        facet_area_sum += 0.5 * area_2
        rad_c = centroid - center
        if rad_c.Length < 0.45 * radius:
            return None
        cos_ang = nf.dot(rad_c) / (area_2 * rad_c.Length)
        if abs(cos_ang) < 0.65:
            return None
        s = 1 if cos_ang > 0.0 else -1
        if facet_sign and s != facet_sign:
            return None
        facet_sign = s

    if facet_sign == 0:
        return None

    boundary_eids = [eid for eid, cnt in edge_use_count.items() if cnt == 1]
    arcs = getattr(definition, "arcs", None) or {}
    if not boundary_eids:
        xs, ys, zs = zip(*pts_xyz, strict=True)
        if min(max(cs) - min(cs) for cs in (xs, ys, zs)) < 1.5 * radius:
            return None
        axis_dir = App.Vector(0.0, 0.0, 1.0)
        v_min, v_max = -0.5 * math.pi, 0.5 * math.pi
    else:
        boundary_cids = {definition.edges[eid].curve_id for eid in boundary_eids}
        if (
            len(boundary_cids) == 1
            and None not in boundary_cids
            and curve_edge_counts is not None
        ):
            cid = next(iter(boundary_cids))
            arc = arcs.get(cid)
            if (
                arc is None
                or not arc.is_full_circle
                or len(boundary_eids) != curve_edge_counts.get(cid, 0)
            ):
                return None
            params = _circle_arc_params(arc)
            if params is None:
                return None
            rim_c, _ax, _ay, rim_n, rim_r = params
            h_proj = (rim_c - center).dot(rim_n)
            if ((rim_c - center) - rim_n * h_proj).Length > 2e-3 * radius:
                return None
            if abs(math.hypot(h_proj, rim_r) - radius) > 2e-3 * radius:
                return None
            rel_hs = [(App.Vector(*p) - rim_c).dot(rim_n) for p in pts_xyz]
            if min(rel_hs) >= -2e-3 * radius and max(rel_hs) > 0.05 * radius:
                axis_dir = rim_n
            elif max(rel_hs) <= 2e-3 * radius and min(rel_hs) < -0.05 * radius:
                axis_dir = -rim_n
            else:
                return None
            # Snap (center, radius) onto the exact ArcCurve rim so the cap's
            # Part.Circle edge coincides with the dome boundary within sewShape.
            h_rim = (rim_c - center).dot(axis_dir)
            c_exact = rim_c - axis_dir * h_rim
            r_exact = math.hypot(h_rim, rim_r)
            for x, y, z in pts_xyz:
                if abs(math.sqrt((x - c_exact.x) ** 2 + (y - c_exact.y) ** 2 + (z - c_exact.z) ** 2) - r_exact) > 1e-3 * r_exact:
                    return None
            center, radius = c_exact, r_exact
            v_min = math.asin(max(-1.0, min(1.0, h_rim / radius)))
            v_max = 0.5 * math.pi
        elif (
            len(boundary_cids) == 2
            and None not in boundary_cids
            and curve_edge_counts is not None
        ):
            cids = list(boundary_cids)
            by_c = {
                c: [e for e in boundary_eids if definition.edges[e].curve_id == c]
                for c in cids
            }
            if any(len(by_c[c]) != curve_edge_counts.get(c, 0) for c in cids):
                return None
            a1, a2 = arcs.get(cids[0]), arcs.get(cids[1])
            if a1 is None or a2 is None or not (a1.is_full_circle and a2.is_full_circle):
                return None
            p1, p2 = _circle_arc_params(a1), _circle_arc_params(a2)
            if p1 is None or p2 is None:
                return None
            rc1, _, _, rn1, rr1 = p1
            rc2, _, _, rn2, rr2 = p2
            if abs(abs(rn1.dot(rn2)) - 1.0) > 1e-4:
                return None
            axis_dir = rn1
            if (rc2 - rc1).dot(axis_dir) < 0.0:
                rc1, rc2 = rc2, rc1
                rr1, rr2 = rr2, rr1
            span_h = (rc2 - rc1).dot(axis_dir)
            if span_h <= 1e-3 * radius or ((rc2 - rc1) - axis_dir * span_h).Length > 1e-3 * radius:
                return None
            d1 = (rr1 * rr1 - rr2 * rr2 - span_h * span_h) / (2.0 * span_h)
            d2 = d1 + span_h
            c_exact = 0.5 * ((rc1 - axis_dir * d1) + (rc2 - axis_dir * d2))
            r_exact = 0.5 * (math.hypot(d1, rr1) + math.hypot(d2, rr2))
            if (c_exact - center).Length > 5e-3 * radius or abs(r_exact - radius) > 2e-3 * radius:
                return None
            for x, y, z in pts_xyz:
                if abs(math.sqrt((x - c_exact.x) ** 2 + (y - c_exact.y) ** 2 + (z - c_exact.z) ** 2) - r_exact) > 1e-3 * r_exact:
                    return None
            hs = [(App.Vector(*p) - c_exact).dot(axis_dir) for p in pts_xyz]
            if min(hs) < d1 - 2e-3 * r_exact or max(hs) > d2 + 2e-3 * r_exact:
                return None
            center, radius = c_exact, r_exact
            v_min = math.asin(max(-1.0, min(1.0, d1 / radius)))
            v_max = math.asin(max(-1.0, min(1.0, d2 / radius)))
        else:
            # Open spherical cap without ArcCurve metadata: only fit when no
            # adjacent face shares the straight boundary segments.
            if any(len(edge_faces.get(eid, ())) > 1 for eid in boundary_eids):
                return None
            b_adj: dict = {}
            for eid in boundary_eids:
                e = definition.edges[eid]
                b_adj.setdefault(e.v1_id, []).append(e.v2_id)
                b_adj.setdefault(e.v2_id, []).append(e.v1_id)
            if len(b_adj) < 4 or any(len(nb) != 2 for nb in b_adj.values()):
                return None
            ordered_vids = [next(iter(b_adj))]
            prev_vid = None
            while True:
                cur_vid = ordered_vids[-1]
                nxt_vids = [v for v in b_adj[cur_vid] if v != prev_vid]
                if not nxt_vids:
                    return None
                nxt_vid = nxt_vids[0]
                if nxt_vid == ordered_vids[0]:
                    break
                ordered_vids.append(nxt_vid)
                prev_vid = cur_vid
                if len(ordered_vids) > len(b_adj):
                    return None
            if len(ordered_vids) != len(b_adj):
                return None
            b_vecs = []
            for vid in ordered_vids:
                vv = definition.vertices[vid]
                b_vecs.append(App.Vector(vv.x * INCH_TO_MM, vv.y * INCH_TO_MM, vv.z * INCH_TO_MM))
            b_mean = sum(b_vecs, App.Vector()) / len(b_vecs)
            b_rel = [v - b_mean for v in b_vecs]
            rim_n = App.Vector()
            for a, b in zip(b_rel, b_rel[1:] + b_rel[:1], strict=True):
                rim_n += a.cross(b)
            if rim_n.Length <= 1e-9:
                return None
            rim_n.normalize()
            if max(abs(v.dot(rim_n)) for v in b_rel) > 2e-3 * radius:
                return None
            h_rim = (b_mean - center).dot(rim_n)
            hs = [(App.Vector(*p) - center).dot(rim_n) for p in pts_xyz]
            if min(hs) >= h_rim - 2e-3 * radius and max(hs) > h_rim + 0.05 * radius:
                axis_dir = rim_n
                v_min = math.asin(max(-1.0, min(1.0, h_rim / radius)))
                v_max = 0.5 * math.pi
            elif max(hs) <= h_rim + 2e-3 * radius and min(hs) < h_rim - 0.05 * radius:
                axis_dir = -rim_n
                v_min = math.asin(max(-1.0, min(1.0, -h_rim / radius)))
                v_max = 0.5 * math.pi
            else:
                return None

    if v_max - v_min <= 1e-4:
        return None
    try:
        sph = Part.Sphere()
        sph.Center = center
        sph.Radius = radius
        sph.Axis = axis_dir
        face_shape = sph.toShape(0.0, 2.0 * math.pi, v_min, v_max)
        u_mid = math.pi
        v_mid = 0.5 * (v_min + v_max)
        n_built = face_shape.normalAt(u_mid, v_mid)
        rad_mid = sph.value(u_mid, v_mid) - center
        if n_built.dot(rad_mid) * facet_sign < 0.0:
            face_shape.reverse()
        if not face_shape.isValid() or face_shape.Area <= 0.0:
            return None
        if not (0.80 * face_shape.Area <= facet_area_sum <= 1.05 * face_shape.Area):
            return None
        return face_shape
    except Exception:
        return None

def _build_own_geometry(
    definition,
    model,
    stats,
    inherited_material_id,
    out_face_uvs=None,
    out_soft_midpoints=None,
    out_face_materials=None,
    out_face_tags=None,
):
    """One definition's OWN faces and loose-edge runs (not its nested
    instances), in its local space: ``(shapes, colors)``, where ``colors``
    holds one RGBA per face in the order the faces appear in ``shapes``
    (wires and arcs add no colour, since DiffuseColor is indexed by
    Shape.Faces). Shared by the merged import (_get_local_shape) and the
    component hierarchy (_HierarchyImport)."""
    openskp_mod = _require_openskp()

    tex_ctx = stats.get("_tex_ctx") if out_face_uvs is not None else None
    layer_id_to_name = stats.get("_layer_id_to_name") or {}
    fit_curved = bool(stats.get("fit_curved_surfaces"))
    curve_edge_counts = None
    if fit_curved and getattr(definition, "arcs", None):
        curve_edge_counts = {}
        for edge in definition.edges.values():
            if edge.curve_id is not None:
                curve_edge_counts[edge.curve_id] = curve_edge_counts.get(edge.curve_id, 0) + 1

    shapes = []
    colors = []
    fitted_face_ids = set()
    edge_faces = {}
    if fit_curved:
        groups, edge_faces = _group_smooth_faces(definition, model, inherited_material_id, tex_ctx=tex_ctx)
        for group_faces, group_color in groups:
            fitted = _fit_cylinder_or_cone(definition, group_faces, curve_edge_counts)
            if fitted is None:
                sph_face = _fit_sphere(definition, group_faces, curve_edge_counts, edge_faces)
                if sph_face is not None:
                    fitted = ("sphere", sph_face)
            if fitted is not None:
                kind, surf_face = fitted
                fitted_face_ids.update(f.id for f in group_faces)
                stats["faces_built"] += len(group_faces)
                key = {
                    "cylinder": "cylinders_built",
                    "cone": "cones_built",
                    "sphere": "spheres_built",
                }[kind]
                stats[key] = stats.get(key, 0) + 1
                shapes.append(surf_face)
                colors.append(group_color)
                if out_face_materials is not None:
                    out_face_materials.append(
                        _resolve_face_material_name(group_faces[0], model, inherited_material_id)
                    )
                if out_face_tags is not None:
                    out_face_tags.append(_resolve_face_tag(group_faces[0], layer_id_to_name))
                if tex_ctx is not None:
                    out_face_uvs.append(
                        _build_face_uv_record(
                            group_faces[0], surf_face, model, inherited_material_id, tex_ctx, curved=True
                        )
                    )
            else:
                stats["curved_groups_unfitted"] = stats.get("curved_groups_unfitted", 0) + 1

    # Keep neighbouring flat faces connected (#18): an arc whose edges also
    # belong to a non-coplanar face that stayed faceted must keep its polygon
    # segments on the cap too, rather than opening a crescent gap along the rim.
    allowed_curve_counts = None
    if curve_edge_counts:
        allowed_curve_counts = dict(curve_edge_counts)
        for cid in list(allowed_curve_counts):
            arc = definition.arcs.get(cid)
            params = _circle_arc_params(arc) if arc is not None else None
            if params is None:
                allowed_curve_counts.pop(cid, None)
                continue
            center, _ax, _ay, normal, radius = params
            plane_tol = max(1e-4, 1e-3 * radius)
            blocked = False
            for eid, edge in definition.edges.items():
                if edge.curve_id != cid:
                    continue
                for fid in edge_faces.get(eid, ()):
                    if fid in fitted_face_ids:
                        continue
                    f_other = definition.faces[fid]
                    for lp in f_other.loops:
                        for feid, _fsign in lp:
                            fe = definition.edges.get(feid)
                            if fe is None:
                                continue
                            for vid in (fe.v1_id, fe.v2_id):
                                vv = definition.vertices.get(vid)
                                if vv is None:
                                    continue
                                pt = App.Vector(vv.x * INCH_TO_MM, vv.y * INCH_TO_MM, vv.z * INCH_TO_MM)
                                if abs((pt - center).dot(normal)) > plane_tol:
                                    blocked = True
                                    break
                            if blocked:
                                break
                        if blocked:
                            break
                    if blocked:
                        break
                if blocked:
                    break
            if blocked:
                allowed_curve_counts.pop(cid, None)

    for face in definition.faces.values():
        if face.id in fitted_face_ids:
            continue
        stats["faces_built"] += 1
        shape = _make_face_shape(definition, face, allowed_curve_counts, stats)
        if shape is not None:
            faces = [shape] if shape.ShapeType == "Face" else shape.Faces
            # Flatten only this source face's triangles, preserving component
            # nesting and a face-only leaf compound for downstream CAD tools.
            shapes.extend(faces)
            color = _resolve_face_color(face, model, inherited_material_id)
            colors.extend([color] * len(faces))
            if out_face_materials is not None:
                mat_name = _resolve_face_material_name(face, model, inherited_material_id)
                out_face_materials.extend([mat_name] * len(faces))
            if out_face_tags is not None:
                face_tag = _resolve_face_tag(face, layer_id_to_name)
                out_face_tags.extend([face_tag] * len(faces))
            if tex_ctx is not None:
                for bf in faces:
                    out_face_uvs.append(
                        _build_face_uv_record(face, bf, model, inherited_material_id, tex_ctx, curved=False)
                    )
            if len(faces) > 1:
                stats["faces_triangulated"] = stats.get("faces_triangulated", 0) + 1
                stats["triangles_built"] = stats.get("triangles_built", 0) + len(faces)
        else:
            stats["faces_skipped"] += 1
            App.Console.PrintLog(
                f"openskp: skipped face {face.id} in {definition.name or '(model root)'!r}: "
                "could not construct a valid face without changing its boundaries\n"
            )

    if out_soft_midpoints is not None:
        for edge in definition.edges.values():
            if not (edge.soft or edge.smooth or edge.hidden):
                continue
            v1 = definition.vertices.get(edge.v1_id)
            v2 = definition.vertices.get(edge.v2_id)
            if v1 is not None and v2 is not None and len(out_soft_midpoints) < 8000:
                out_soft_midpoints.append(
                    (
                        0.5 * (v1.x + v2.x) * INCH_TO_MM,
                        0.5 * (v1.y + v2.y) * INCH_TO_MM,
                        0.5 * (v1.z + v2.z) * INCH_TO_MM,
                    )
                )

    # Loose edges (SketchUp's own way of storing drawing/construction
    # geometry: a light-gauge-steel or structural-framing member is
    # routinely drawn this way, not as a solid) - deliberately outside
    # the faces loop above, since a curve-only definition has no faces
    # at all and would otherwise contribute nothing to the import. Runs
    # each become their own Part.Wire in the same compound as the faces -
    # FreeCAD's compounds hold mixed face/wire content natively. No color
    # entry - DiffuseColor is indexed by Shape.Faces, which a wire never
    # contributes to.
    for edge_ids, vertex_ids, closed in openskp_mod.loose_edge_runs(definition):
        stats["edge_runs_built"] += 1
        pts = []
        complete = True
        for vid in vertex_ids:
            v = definition.vertices.get(vid)
            if v is None:
                complete = False
                break
            pts.append((v.x * INCH_TO_MM, v.y * INCH_TO_MM, v.z * INCH_TO_MM))
        arc_edge = _make_arc_edge(definition, edge_ids) if complete else None
        if arc_edge is not None:
            stats["arcs_built"] += 1
            shapes.append(arc_edge)
            continue
        wire = _make_loose_edge_wire(pts, closed) if complete else None
        if wire is not None:
            shapes.append(wire)
        else:
            stats["edge_runs_skipped"] += 1
    if stats.get("make_solids"):
        faces = [s for s in shapes if s.ShapeType == "Face"]
        others = [s for s in shapes if s.ShapeType != "Face"]
        solid_shapes, colors = _make_solids(
            faces,
            colors,
            stats,
            face_uvs=out_face_uvs,
            face_materials=out_face_materials,
            face_tags=out_face_tags,
        )
        shapes = solid_shapes + others
    return shapes, colors

# SketchUp's own Hide flag (Edit > Hide) on a face, group or component, apart
# from tags. Content hidden this way is imported, but as hidden objects:
# buckets keyed by tag name (merged layout, placed copies, world annotations)
# keep it under the tag's name plus this marker, so it never shares an object
# with the tag's visible content.
_HIDDEN_BUCKET = "\x00hidden"

def _hidden_bucket(layer_name):
    """The bucket key for ``layer_name``'s content hidden in SketchUp."""
    return layer_name if layer_name.endswith(_HIDDEN_BUCKET) else layer_name + _HIDDEN_BUCKET

def _bucket_layer(key):
    """``(tag name, hidden in SketchUp)`` for a bucket key."""
    if key.endswith(_HIDDEN_BUCKET):
        return key[: -len(_HIDDEN_BUCKET)], True
    return key, False

def _bucket_label(key):
    """A bucket key as an object label: the tag name, marked when hidden."""
    layer_name, hidden = _bucket_layer(key)
    if hidden:
        return translate("OpenSKP", "{name} (hidden in SketchUp)").format(name=layer_name)
    return layer_name

class _DefinitionFaces:
    """A definition seen with only some of its faces and edges; every other
    attribute is the definition's own. ``all_edges`` still has every edge, to
    tell a whole curve from one only partly in this view."""

    def __init__(self, definition, faces, edges):
        self._definition = definition
        self.faces = faces
        self.edges = edges
        self.all_edges = definition.edges

    def __getattr__(self, name):
        return getattr(self._definition, name)

def _visible_and_hidden_faces(definition, stats):
    """``(visible, hidden)`` views of ``definition`` for faces and loose edges
    hidden in SketchUp: ``(definition, None)`` when none is. ``hidden`` holds
    the hidden faces with their edges and the hidden loose edges; ``visible``
    the other faces and every other edge, without those only hidden faces use,
    so those edges don't turn into loose wires.
    Kept on ``stats`` so each definition is split once and the views (and
    their ids) live as long as the import."""
    cache = stats.setdefault("_face_views", {})
    hit = cache.get(id(definition))
    if hit is not None and hit[0] is definition:
        return hit[1], hit[2]
    faces = definition.faces
    hidden_ids = {fid for fid, f in faces.items() if getattr(f, "hidden", False)}

    def used_edges(fs):
        return {eid for f in fs for lp in f.loops for eid, _sign in lp}

    # openskp.loose_edge_runs() returns hidden edges too. Edges of faces are not
    # split off: hiding one only changes how the face's outline is drawn.
    hidden_loose = {eid for eid, e in definition.edges.items() if getattr(e, "hidden", False)}
    if hidden_loose:
        hidden_loose -= used_edges(faces.values())
    if not hidden_ids and not hidden_loose:
        views = (definition, None)
    else:
        visible_faces = {fid: f for fid, f in faces.items() if fid not in hidden_ids}
        hidden_faces = {fid: f for fid, f in faces.items() if fid in hidden_ids}
        on_visible = used_edges(visible_faces.values())
        on_hidden = used_edges(hidden_faces.values()) | hidden_loose
        views = (
            _DefinitionFaces(
                definition,
                visible_faces,
                {eid: e for eid, e in definition.edges.items() if eid not in on_hidden or eid in on_visible},
            ),
            _DefinitionFaces(
                definition, hidden_faces, {eid: e for eid, e in definition.edges.items() if eid in on_hidden}
            ),
        )
    cache[id(definition)] = (definition,) + views
    return views

def _get_local_shape(
    definition, model, stats, shape_cache, visiting, progress=None,
    inherited_material_id=None, inherited_layer="Layer0",
):
    """Returns ``{layer_name: (compound_shape, colors)}`` - this
    definition's own faces/loose-edge runs (all attributed to
    ``inherited_layer``, the layer this whole placement context is on -
    see the module docstring's "Layers" section for why per-FACE layer
    overrides are deliberately out of scope), plus every nested
    instance's own per-layer geometry, transformed into this
    definition's local space and merged in - a definition placed once
    under an unlayered context and once inside a "Studs"-tagged group
    can genuinely split across two different output objects.
    ``colors`` is a list of RGBA tuples matching ``compound_shape.Faces``
    order, same invariant materials already established.

    Cached by (definition identity, inherited_material_id,
    inherited_layer): the SAME definition can legitimately render with
    different fallback colors AND land in different layer buckets
    depending on what an ancestor group/component painted itself with or
    tagged itself as (SketchUp's own paint/tag-inheritance rules) -
    caching on identity alone would silently merge those into whichever
    context was built first, same class of bug already found and fixed
    for build_instanced_scene()'s mesh_resource_for.
    """
    key = (id(definition), inherited_material_id, inherited_layer)
    if key in shape_cache:
        return shape_cache[key]
    if key in visiting:
        return {}  # a real cycle in the instance graph - bail, don't spin
    visiting = visiting | {key}

    track_uvs = stats.get("_tex_ctx") is not None
    uv_cache = stats.setdefault("_merged_uv_cache", {}) if track_uvs else None
    meta_cache = stats.setdefault("_merged_face_meta_cache", {})
    buckets: dict = {}  # layer_name -> {"shapes": [...], "colors": [...], "mats": [...], "tags": [...], ...}

    def bucket(layer_name):
        if track_uvs:
            return buckets.setdefault(
                layer_name, {"shapes": [], "colors": [], "mats": [], "tags": [], "uvs": [], "soft": []}
            )
        return buckets.setdefault(layer_name, {"shapes": [], "colors": [], "mats": [], "tags": []})

    visible_def, hidden_def = _visible_and_hidden_faces(definition, stats)
    for part_def, part_key in ((visible_def, inherited_layer), (hidden_def, _hidden_bucket(inherited_layer))):
        if part_def is None:
            continue
        own_uvs = [] if track_uvs else None
        own_soft = [] if track_uvs else None
        own_mats = []
        own_tags = []
        own_shapes, own_colors = _build_own_geometry(
            part_def,
            model,
            stats,
            inherited_material_id,
            out_face_uvs=own_uvs,
            out_soft_midpoints=own_soft,
            out_face_materials=own_mats,
            out_face_tags=own_tags,
        )
        if own_shapes:
            b = bucket(part_key)
            b["shapes"].extend(own_shapes)
            b["colors"].extend(own_colors)
            b["mats"].extend(own_mats)
            b["tags"].extend(own_tags)
            if track_uvs:
                b["uvs"].extend(own_uvs)
                b["soft"].extend(own_soft)

    for inst in definition.instances:
        child_def = model.definitions.get(inst.ref_idx)
        if child_def is None:
            continue
        # An instance's own painted material_id/explicit layer overrides
        # whatever this definition itself inherited, for both that
        # child's own unpainted/untagged content AND everything nested
        # further inside it - matching SketchUp's own paint/tag-
        # inheritance rules (see model.py's Instance.material_id and
        # Instance.layer docstrings).
        child_material = inst.material_id if inst.material_id is not None else inherited_material_id
        child_layer = inst.layer if inst.layer else inherited_layer
        child_key = (id(child_def), child_material, child_layer)
        child_buckets = _get_local_shape(
            child_def, model, stats, shape_cache, visiting, progress, child_material, child_layer
        )
        if not child_buckets:
            continue
        stats["placements"] += 1
        matrix = _to_freecad_matrix(inst.matrix)
        child_uv_map = uv_cache.get(child_key, {}) if track_uvs else None
        child_meta_map = meta_cache.get(child_key, {})
        for layer_name, (child_shape, child_colors) in child_buckets.items():
            # transformed(copy=False): a copy that is only moved or rotated keeps
            # sharing the child's geometry under a new placement. Copying it
            # at every nesting level made a 174 MB model need far more memory
            # than the PC had (#79). OCCT still copies the geometry when the
            # placement scales or mirrors, so the result is the same.
            placed = child_shape.transformed(matrix, False, True)
            # checkScale=True: without it, Shape.transformShape() silently
            # falls back to OCCT's similarity-only gp_Trsf transform, which
            # cannot represent non-uniform scale and collapses it to the
            # geometric mean of the three axes instead - confirmed directly
            # (a 2x/3x/0.5x placement came out a flat ~1.44x on every axis).
            # checkScale=True makes it detect that case and use the general
            # (BRepBuilderAPI_GTransform) transform instead, which preserves
            # non-uniform scale exactly - same cost for the common case
            # (uniform scale/rotation-only placements, the vast majority),
            # only doing the more general math when a placement actually
            # needs it.
            # A placement hidden in SketchUp hides everything inside it.
            b = bucket(_hidden_bucket(layer_name) if inst.hidden else layer_name)
            b["shapes"].append(placed)
            b["colors"].extend(child_colors)
            c_mats, c_tags = child_meta_map.get(layer_name, ([], []))
            b["mats"].extend(c_mats)
            b["tags"].extend(c_tags)
            if track_uvs:
                c_uvs, c_soft = child_uv_map.get(layer_name, ([], []))
                b["uvs"].extend(_transform_uv_records(c_uvs, inst.matrix, placed.Faces))
                if c_soft and len(b["soft"]) < 8000:
                    room = 8000 - len(b["soft"])
                    for sm in c_soft[:room]:
                        mp = matrix.multVec(App.Vector(sm[0], sm[1], sm[2]))
                        b["soft"].append((mp.x, mp.y, mp.z))

    result = {}
    uv_result = {} if track_uvs else None
    meta_result = {}
    for layer_name, b in buckets.items():
        if not b["shapes"]:
            continue
        result[layer_name] = (Part.makeCompound(b["shapes"]), b["colors"])
        meta_result[layer_name] = (b["mats"], b["tags"])
        if track_uvs:
            uv_result[layer_name] = (b["uvs"], b["soft"])
    shape_cache[key] = result
    meta_cache[key] = meta_result
    if track_uvs:
        uv_cache[key] = uv_result

    # A real building-scale file can have thousands of unique definitions;
    # a totally silent multi-minute call looks identical to a hang from
    # the outside without some visible sign of progress. The GUI gets
    # FreeCAD's own native progress bar (Base.ProgressIndicator, the same
    # mechanism its Draft/DXF importer uses); the console print is the
    # fallback for headless/freecadcmd runs, where there's no status bar
    # to draw a bar in at all.
    if progress is not None:
        progress.next()
    elif len(shape_cache) % 200 == 0:
        App.Console.PrintLog(f"openskp: ...{len(shape_cache)} unique definitions built so far\n")

    return result

_PARAM_PATH = "User parameter:BaseApp/Preferences/Mod/OpenSKP"

# The statistics of the most recent import_skp() call, for tests and scripts:
# under headless freecadcmd there is no ViewObject to read colours back from.
last_import_stats: dict = {}

# The on/off import options a user can set under Edit > Preferences > Import-Export >
# SketchUp (freecad/openskp_importer/preferences.py) or Tools > Edit parameters:
# (parameter, label, default, what it does). The importer reads its defaults from here
# too, so the page always shows the defaults the importer uses. MergeOnImport is not in
# it: unset, it means "decide by the size of the model" (_resolve_import_layout).
IMPORT_PREFERENCES = (
    (
        "MakeSolids",
        QT_TRANSLATE_NOOP("OpenSKP", "Make solids"),
        False,
        QT_TRANSLATE_NOOP(
            "OpenSKP",
            "Sews each component's faces and turns every closed shell into a solid. "
            "Faces that close no volume stay faces.",
        ),
    ),
    (
        "ImportAssemblies",
        QT_TRANSLATE_NOOP("OpenSKP", "Assemblies for components that hold other components"),
        False,
        QT_TRANSLATE_NOOP(
            "OpenSKP",
            "A component or group with others inside becomes an Assembly; the parts inside "
            "stay App::Part. Keeps the components unless the layout is set to merged.",
        ),
    ),
    (
        "FitCurvedSurfaces",
        QT_TRANSLATE_NOOP("OpenSKP", "Curved surfaces"),
        False,
        QT_TRANSLATE_NOOP(
            "OpenSKP",
            "Replaces faceted cylinders, cones and spheres with true curved faces, and "
            "circles and arcs with true circle edges. Faces that fit none stay faceted.",
        ),
    ),
    (
        "ImportAnnotations",
        QT_TRANSLATE_NOOP("OpenSKP", "Texts and dimensions"),
        True,
        QT_TRANSLATE_NOOP(
            "OpenSKP",
            "Imports SketchUp's texts and linear dimensions as Draft texts and dimensions.",
        ),
    ),
    (
        "ImportTextures",
        QT_TRANSLATE_NOOP("OpenSKP", "Textured materials"),
        False,
        QT_TRANSLATE_NOOP(
            "OpenSKP",
            "Shows the images of SketchUp's textured materials on the imported faces. "
            "Off: every face gets a plain colour.",
        ),
    ),
)

_PREFERENCE_DEFAULTS = {name: default for name, _label, default, _text in IMPORT_PREFERENCES}

def _stored_bool_preference(name):
    """The Boolean ``name`` under BaseApp/Preferences/Mod/OpenSKP as ``True`` or
    ``False`` when it is stored, or ``None`` when it is not."""
    try:
        params = App.ParamGet(_PARAM_PATH)
        for kind, key, value in params.GetContents() or ():
            if key == name and kind == "Boolean":
                return bool(value)
        if hasattr(params, "GetBools") and name in (params.GetBools() or ()):
            return bool(params.GetBool(name, False))
        return None
    except Exception:
        return None

def _bool_preference(name, default=None):
    """A Boolean preference of BaseApp/Preferences/Mod/OpenSKP; when it is not stored,
    ``default``, or the default in IMPORT_PREFERENCES."""
    if default is None:
        default = _PREFERENCE_DEFAULTS.get(name, False)
    stored = _stored_bool_preference(name)
    return bool(default) if stored is None else stored

def set_bool_preference(name, value):
    """Stores the Boolean preference ``name``, or removes it when ``value`` is ``None`` or
    its default (#57). A default is not stored: a stored value looks like the user's own
    choice, so a default that changes in a later version would never reach them."""
    params = App.ParamGet(_PARAM_PATH)
    if value is None or (name in _PREFERENCE_DEFAULTS and bool(value) == _PREFERENCE_DEFAULTS[name]):
        params.RemBool(name)
    else:
        params.SetBool(name, bool(value))

def _merge_on_import_preference():
    """Returns the ``MergeOnImport`` Boolean preference under
    BaseApp/Preferences/Mod/OpenSKP as ``True`` or ``False`` when explicitly
    set by the user, or ``None`` when the key is not set (#38)."""
    return _stored_bool_preference("MergeOnImport")

def _placed_definition_count(model):
    """How many definitions the model actually places, directly or inside other
    placed components. SketchUp keeps deleted and never-placed components in the
    file until Purge Unused is run, so this can be far below
    ``len(model.definitions)`` (#79)."""
    seen = set()
    todo = [inst.ref_idx for inst in model.root.instances]
    while todo:
        ref = todo.pop()
        if ref in seen:
            continue
        definition = model.definitions.get(ref)
        if definition is None:
            continue
        seen.add(ref)
        todo.extend(inst.ref_idx for inst in definition.instances)
    return len(seen)

def _resolve_import_layout(merge_arg, num_definitions, assemblies_requested=False):
    """Returns ``(merge_bool, layout_reason)`` where ``layout_reason`` is
    ``'argument'``, ``'preference'``, ``'assemblies'`` or ``'automatic'`` (#38).
    ``num_definitions`` is the number of placed definitions (#79)."""
    if merge_arg is not None:
        return bool(merge_arg), "argument"
    pref = _merge_on_import_preference()
    if pref is not None:
        return bool(pref), "preference"
    if assemblies_requested:
        return False, "assemblies"
    return num_definitions >= _LARGE_HIERARCHY_DEFINITION_THRESHOLD, "automatic"

def _assembly_available():
    """Whether FreeCAD's built-in Assembly module (1.0+) is available and its
    object types are registered."""
    try:
        import AssemblyApp  # noqa: F401

        if App.GuiUp:
            import AssemblyGui  # noqa: F401
        return True
    except Exception:
        return False

def _draft_available():
    """Whether FreeCAD's built-in Draft module is available for annotations."""
    try:
        import Draft  # noqa: F401

        return True
    except Exception:
        return False

_MAX_IMPORTED_ANNOTATIONS = 2000

def _vff_raw_5bcc_by_owner(filepath, skp_parsed):
    """Reads ``5BCC`` linear-dimension records per owning definition from a
    2021+ VFF ``model.dat`` so ``0x5BD1`` axis-constrained dimensions and
    records with unresolved endpoints are detected per definition (#29)."""
    import struct
    import zipfile
    from openskp import _core

    if not filepath or not os.path.isfile(filepath):
        return None
    try:
        with zipfile.ZipFile(filepath, "r") as zf:
            md = zf.read("model.dat")
    except Exception:
        return None

    defs_dict = (skp_parsed or {}).get("defs_dict") or {}
    spans = _core._scan_definition_spans(md, defs_dict)
    view = memoryview(md)
    by_owner = {}
    pos = 0
    n = len(md)
    while True:
        j = md.find(b"\xcc\x5b", pos)
        if j < 0:
            break
        pos = j + 1
        if j + 6 > n:
            continue
        ln = struct.unpack_from("<I", md, j + 2)[0]
        if ln < 40 or j + 6 + ln > n:
            continue
        body = _core._tlv_items(view[j + 6 : j + 6 + ln])
        if not body:
            continue
        tags = [t for t, _ in body]
        if 0x5BCD not in tags or 0x5BCE not in tags:
            continue
        owner = _core._owning_definition(spans, j)
        owner_key = "ROOT" if owner is None else owner
        xaxis = _core._tlv_find(body, 0x5BCF)
        normal = _core._tlv_find(body, 0x5BD0)
        axis_bytes = _core._tlv_find(body, 0x5BD1)
        off_bytes = _core._tlv_find(body, 0x5BD2)
        px_val = struct.unpack("<3d", xaxis) if xaxis and len(xaxis) == 24 else None
        nm_val = struct.unpack("<3d", normal) if normal and len(normal) == 24 else None
        off_val = struct.unpack("<d", off_bytes)[0] if off_bytes and len(off_bytes) == 8 else 0.0
        axis_val = struct.unpack("<I", axis_bytes)[0] if axis_bytes and len(axis_bytes) == 4 else 0
        by_owner.setdefault(owner_key, []).append((axis_val, (px_val, nm_val, off_val)))
    return by_owner

def _text_leader(t):
    """The leader of a text as SketchUp stores it: a vector, not a position.
    ``TextEntity.leader`` (openskp 1.8.0) and the older ``label_point`` hold
    the same value."""
    leader = getattr(t, "leader", None)
    return leader if leader is not None else getattr(t, "label_point", None)

def _is_unpositioned_text(t) -> bool:
    if getattr(t, "leader_type", None) == 0:
        return True
    return getattr(t, "point", None) is None and _text_leader(t) is None

def _unit(v):
    length = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    return None if length <= 1e-9 else (v[0] / length, v[1] / length, v[2] / length)

def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])

def _saved_view_axes(model):
    """``(right, up)`` unit vectors of the view the model was saved with, in
    SketchUp space, or ``None`` when the file has no usable camera. A
    view-based text leader is stored in this frame."""
    cam = getattr(model, "camera", None)
    if cam is None:
        return None
    try:
        sight = _unit(tuple(float(t) - float(e) for t, e in zip(cam.target, cam.eye, strict=True)))
        if sight is None:
            return None
        right = _unit(_cross(sight, tuple(float(c) for c in cam.up)))
        if right is None:
            return None
        return right, _cross(right, sight)
    except (TypeError, ValueError):
        return None

def _text_label_position_in(txt, world_m13, view_axes):
    """Where a text label sits, ``(x, y, z)`` in inches in SketchUp world space.

    SketchUp stores the anchor ``point`` in the space of the group or
    component that owns the text, and the leader as a vector from it: in that
    same space for a pushpin leader (``leader_type`` 2), and in the saved
    view's frame (x to the right, y up on screen) for a view-based one
    (``leader_type`` 1). Without a saved view a view-based label is put on
    its anchor."""
    leader = _text_leader(txt)
    if txt.point is None:
        return tuple(float(c) for c in _transform_inch_point(leader, world_m13))
    anchor = tuple(float(c) for c in _transform_inch_point(txt.point, world_m13))
    if leader is None:
        return anchor
    if getattr(txt, "leader_type", 2) == 1:
        if view_axes is None:
            return anchor
        right, up = view_axes
        lx, ly = float(leader[0]), float(leader[1])
        return tuple(anchor[i] + right[i] * lx + up[i] * ly for i in range(3))
    if world_m13 is None:
        offset = tuple(float(c) for c in leader)
    else:
        s = world_m13[12] if len(world_m13) > 12 else 1.0
        vx, vy, vz = (float(c) for c in leader)
        offset = (
            (world_m13[0] * vx + world_m13[1] * vy + world_m13[2] * vz) * s,
            (world_m13[3] * vx + world_m13[4] * vy + world_m13[5] * vz) * s,
            (world_m13[6] * vx + world_m13[7] * vy + world_m13[8] * vz) * s,
        )
    return tuple(anchor[i] + offset[i] for i in range(3))

def _is_vff_axis_misaligned(a, b, axis_val, p_norm, p_x) -> bool:
    """Returns True when a 2021+ dimension has an axis constraint (5BD1 == 1 for
    plane X axis ``5BD0``, 5BD1 == 2 for plane Y axis ``5BCF x 5BD0``) and
    ``b - a`` is not parallel to that constraint axis."""
    if axis_val == 0:
        return False
    if a is None or b is None or p_norm is None or p_x is None:
        return True
    if axis_val == 1:
        cx, cy, cz = float(p_x[0]), float(p_x[1]), float(p_x[2])
    elif axis_val == 2:
        nx, ny, nz = float(p_norm[0]), float(p_norm[1]), float(p_norm[2])
        xx, xy, xz = float(p_x[0]), float(p_x[1]), float(p_x[2])
        cx = ny * xz - nz * xy
        cy = nz * xx - nx * xz
        cz = nx * xy - ny * xx
    else:
        return True
    dx = float(b[0]) - float(a[0])
    dy = float(b[1]) - float(a[1])
    dz = float(b[2]) - float(a[2])
    seg_len = math.sqrt(dx * dx + dy * dy + dz * dz)
    c_len = math.sqrt(cx * cx + cy * cy + cz * cz)
    if seg_len <= 1e-9 or c_len <= 1e-9:
        return False
    cos_ang = abs(dx * cx + dy * cy + dz * cz) / (seg_len * c_len)
    return (1.0 - cos_ang) > 1e-4

def _is_misaligned_constrained_dim(dim, is_vff=False) -> bool:
    if hasattr(dim, "measured_direction"):
        return False
    ov = getattr(dim, "offset_vector", None)
    if ov is None or dim.a is None or dim.b is None:
        return False
    dx = float(dim.b[0]) - float(dim.a[0])
    dy = float(dim.b[1]) - float(dim.a[1])
    dz = float(dim.b[2]) - float(dim.a[2])
    seg_len = math.sqrt(dx * dx + dy * dy + dz * dz)
    ox, oy, oz = float(ov[0]), float(ov[1]), float(ov[2])
    ov_len = math.sqrt(ox * ox + oy * oy + oz * oz)
    if seg_len <= 1e-9 or ov_len <= 1e-9:
        return False
    p_norm = getattr(dim, "plane_x", None) if is_vff else getattr(dim, "normal", None)
    if p_norm is not None:
        nx, ny, nz = float(p_norm[0]), float(p_norm[1]), float(p_norm[2])
        cx = ny * oz - nz * oy
        cy = nz * ox - nx * oz
        cz = nx * oy - ny * ox
        c_len = math.sqrt(cx * cx + cy * cy + cz * cz)
        if c_len > 1e-9:
            cos_ang = abs(dx * cx + dy * cy + dz * cz) / (seg_len * c_len)
            return (1.0 - cos_ang) > 1e-4
    dot = abs(dx * ox + dy * oy + dz * oz)
    return dot > 1e-4 * seg_len * ov_len

def _tag_dimension(dim, is_vff, extra=None):
    """Copies ``dim`` with ``_is_vff`` (and optional override fields) attached so
    plane/normal conventions never collide between classic and VFF dimensions."""
    from openskp.model import Dimension

    ov = getattr(dim, "offset_vector", None)
    wrapped = Dimension(
        text=getattr(dim, "text", "") or "",
        hidden=bool(getattr(dim, "hidden", False)),
        a=tuple(dim.a) if getattr(dim, "a", None) is not None else None,
        b=tuple(dim.b) if getattr(dim, "b", None) is not None else None,
        offset=float(getattr(dim, "offset", 0.0) or 0.0),
        plane_x=tuple(dim.plane_x) if getattr(dim, "plane_x", None) is not None else None,
        normal=tuple(dim.normal) if getattr(dim, "normal", None) is not None else None,
        offset_vector=tuple(ov) if ov is not None else None,
        layer=getattr(dim, "layer", "") or "",
    )
    wrapped._is_vff = bool(is_vff)
    if extra:
        for k, v in extra.items():
            if v is not None and not getattr(wrapped, k, None):
                setattr(wrapped, k, v)
    return wrapped

def _extract_model_annotations(model, skp_parsed, filepath=None, stats=None):
    """Collects positioned texts and linear dimensions per definition (including
    ``model.root``) (#29)."""
    import zipfile

    is_vff = bool(filepath and os.path.isfile(filepath) and zipfile.is_zipfile(filepath))
    vff_raw_by_owner = _vff_raw_5bcc_by_owner(filepath, skp_parsed) if is_vff else None

    by_def_id = {}
    all_entries = [("ROOT", model.root), *list(model.definitions.items())]
    for raw_key, defn in all_entries:
        texts = []
        for t in getattr(defn, "texts", None) or ():
            if not (t.text or "").strip():
                continue
            if _is_unpositioned_text(t):
                if stats is not None:
                    stats["texts_skipped_no_position"] = stats.get("texts_skipped_no_position", 0) + 1
                continue
            texts.append(t)

        dims = []
        resolved_dims = []
        for d in getattr(defn, "dimensions", None) or ():
            if d.a is None or d.b is None:
                if stats is not None:
                    stats["dimensions_skipped_unresolved"] = stats.get("dimensions_skipped_unresolved", 0) + 1
                continue
            resolved_dims.append(d)

        if vff_raw_by_owner is not None:
            raw_list = vff_raw_by_owner.get(raw_key, ())
            r_idx = 0
            unresolved_here = 0
            for d in resolved_dims:
                sig = (
                    tuple(d.plane_x) if d.plane_x is not None else None,
                    tuple(d.normal) if d.normal is not None else None,
                    float(d.offset or 0.0),
                )
                found = None
                scan = r_idx
                while scan < len(raw_list):
                    if raw_list[scan][1] == sig:
                        found = scan
                        break
                    scan += 1
                if found is None and r_idx < len(raw_list):
                    found = r_idx
                axis_val = 0
                if found is not None:
                    unresolved_here += found - r_idx
                    axis_val = raw_list[found][0]
                    r_idx = found + 1
                if (
                    axis_val != 0
                    and not hasattr(d, "measured_direction")
                    and _is_vff_axis_misaligned(d.a, d.b, axis_val, d.plane_x, d.normal)
                ) or _is_misaligned_constrained_dim(d, is_vff=True):
                    if stats is not None:
                        stats["constrained_dimensions_skipped"] = stats.get("constrained_dimensions_skipped", 0) + 1
                    continue
                dims.append(_tag_dimension(d, True))
            unresolved_here += len(raw_list) - r_idx
            if unresolved_here > 0 and stats is not None:
                stats["dimensions_skipped_unresolved"] = (
                    stats.get("dimensions_skipped_unresolved", 0) + unresolved_here
                )
        else:
            for d in resolved_dims:
                if _is_misaligned_constrained_dim(d, is_vff=is_vff):
                    if stats is not None:
                        stats["constrained_dimensions_skipped"] = stats.get("constrained_dimensions_skipped", 0) + 1
                    continue
                dims.append(_tag_dimension(d, is_vff))

        by_def_id[id(defn)] = (texts, dims)

    return by_def_id

def _transform_inch_point(pt, m13):
    if m13 is None or len(m13) < 12:
        return (float(pt[0]), float(pt[1]), float(pt[2]))
    from openskp.transforms import transform_point

    return transform_point(_m13_to_m16(m13), float(pt[0]), float(pt[1]), float(pt[2]))

def _transform_inch_vec(vec, m13):
    if m13 is None:
        return App.Vector(float(vec[0]), float(vec[1]), float(vec[2]))
    s = m13[12] if len(m13) > 12 else 1.0
    vx, vy, vz = vec
    return App.Vector(
        (m13[0] * vx + m13[1] * vy + m13[2] * vz) * s,
        (m13[3] * vx + m13[4] * vy + m13[5] * vz) * s,
        (m13[6] * vx + m13[7] * vy + m13[8] * vz) * s,
    )

def _fallback_perp_normal(unit_dir):
    """Returns a unit vector strictly perpendicular to ``unit_dir`` (never
    parallel to ``a - b``, including for vertical dimensions)."""
    ref = App.Vector(0.0, 0.0, 1.0) if abs(unit_dir.z) < 0.9 else App.Vector(0.0, -1.0, 0.0)
    proj = ref - unit_dir * ref.dot(unit_dir)
    if proj.Length <= 1e-9:
        ref = App.Vector(1.0, 0.0, 0.0)
        proj = ref - unit_dir * ref.dot(unit_dir)
    return proj.normalize()

def _dimension_geometry_mm(dim, world_m13):
    """Computes ``(p1_mm, p2_mm, dimline_mm, plane_normal)`` in world space (#29):
    - Applies an offset only when ``openskp`` provides ``Dimension.offset_vector``
      (#621/#623); with ``openskp`` 1.6.0 (or when ``offset_vector`` is ``None``),
      draws the dimension line directly on ``a``-``b`` (``dimline_mm = mid``).
    - Guarantees ``plane_normal`` is unit-length and strictly orthogonal to
      ``p2_mm - p1_mm`` (including vertical dimensions).
    """
    from openskp.model import Dimension

    if dim.a is None or dim.b is None:
        return None
    p1_mm = App.Vector(*(c * INCH_TO_MM for c in _transform_inch_point(dim.a, world_m13)))
    p2_mm = App.Vector(*(c * INCH_TO_MM for c in _transform_inch_point(dim.b, world_m13)))
    seg = p2_mm - p1_mm
    if seg.Length <= 1e-6:
        return None
    seg_dir = App.Vector(seg).normalize()
    mid = (p1_mm + p2_mm) * 0.5

    plane_n = None
    offset_vec = getattr(dim, "offset_vector", None)
    if offset_vec is not None:
        off_mm = _transform_inch_vec(offset_vec, world_m13) * INCH_TO_MM
        dimline_mm = mid + off_mm
        cn = seg_dir.cross(off_mm)
        if cn.Length > 1e-9:
            plane_n = cn.normalize()
    else:
        dimline_mm = mid

    if plane_n is None:
        is_vff = bool(getattr(dim, "_is_vff", False))
        has_classic_plane = "offset_vector" in getattr(Dimension, "__dataclass_fields__", {})
        raw_n = getattr(dim, "plane_x", None) if is_vff else (
            getattr(dim, "normal", None) if has_classic_plane else None
        )
        raw_x = getattr(dim, "normal", None) if is_vff else (
            getattr(dim, "plane_x", None) if has_classic_plane else None
        )
        if raw_n is not None:
            local_a = App.Vector(float(dim.a[0]), float(dim.a[1]), float(dim.a[2]))
            local_b = App.Vector(float(dim.b[0]), float(dim.b[1]), float(dim.b[2]))
            local_seg = local_b - local_a
            local_dir = App.Vector(local_seg).normalize() if local_seg.Length > 1e-9 else seg_dir
            cand = App.Vector(float(raw_n[0]), float(raw_n[1]), float(raw_n[2]))
            cand = cand - local_dir * cand.dot(local_dir)
            if cand.Length > 1e-9:
                local_n = cand.normalize()
                u0 = None
                if raw_x is not None:
                    ux = App.Vector(float(raw_x[0]), float(raw_x[1]), float(raw_x[2]))
                    ux = ux - local_n * ux.dot(local_n)
                    if ux.Length > 1e-9:
                        u0 = ux.normalize()
                if u0 is None:
                    u0 = local_dir
                v0 = local_n.cross(u0).normalize()
                uw = _transform_inch_vec((u0.x, u0.y, u0.z), world_m13)
                vw = _transform_inch_vec((v0.x, v0.y, v0.z), world_m13)
                nw = uw.cross(vw)
                nw = nw - seg_dir * nw.dot(seg_dir)
                if nw.Length > 1e-9:
                    plane_n = nw.normalize()

    if plane_n is None:
        plane_n = _fallback_perp_normal(seg_dir)

    # Project dimline_mm strictly into plane_n so numerical noise from rotated,
    # scaled, or mirrored component transforms can never produce an out-of-plane
    # extension line parallel to Normal (#56).
    off_in_plane = (dimline_mm - mid) - plane_n * (dimline_mm - mid).dot(plane_n)
    if off_in_plane.Length <= 1e-6:
        dimline_mm = mid
    else:
        dimline_mm = mid + off_in_plane

    return p1_mm, p2_mm, dimline_mm, plane_n

def _make_annotations_group(doc, label=None, layer_name=""):
    grp = doc.addObject("App::DocumentObjectGroup", "Annotations")
    grp.Label = translate("OpenSKP", "Annotations") if label is None else label
    grp.addProperty(
        "App::PropertyBool",
        "SketchUpAnnotations",
        "SketchUp",
        "Holds imported SketchUp text and dimension annotations",
    )
    grp.SketchUpAnnotations = True
    if layer_name:
        _set_layer_property(grp, layer_name)
    return grp

def _hide_annotation_obj(obj):
    obj.Visibility = False
    if App.GuiUp and hasattr(obj, "ViewObject") and obj.ViewObject is not None:
        obj.ViewObject.Visibility = False

def _record_annotation_failure(stats, exc):
    stats["annotation_failures"] = stats.get("annotation_failures", 0) + 1
    if not stats.get("_first_annotation_error"):
        stats["_first_annotation_error"] = f"{type(exc).__name__}: {exc}"

def _switch_active_doc(doc):
    prev_doc = App.activeDocument()
    prev_name = prev_doc.Name if prev_doc is not None else None
    switched = prev_name != doc.Name
    if switched:
        App.setActiveDocument(doc.Name)
    return switched, prev_name

def _restore_active_doc(switched, prev_name):
    if switched and prev_name and prev_name in App.listDocuments():
        App.setActiveDocument(prev_name)

def _draft_dimension_override(raw_text):
    """Maps SketchUp's ``<>`` measured-value token onto FreeCAD Draft's ``$dim``
    override placeholder; returns ``""`` when no override is needed."""
    stripped = (raw_text or "").strip()
    if not stripped or stripped == "<>":
        return ""
    return raw_text.replace("<>", "$dim")

def _draft_dimension_label(raw_text, dist_mm):
    formatted = f"{dist_mm:.1f} mm"
    stripped = (raw_text or "").strip()
    if not stripped:
        return translate("OpenSKP", "Dimension ({distance})").format(distance=formatted)
    if "<>" in raw_text:
        return (
            raw_text.replace("<>", formatted).strip()
            or translate("OpenSKP", "Dimension ({distance})").format(distance=formatted)
        )
    return stripped

def _cleanup_new_orphans(doc, before_names):
    for orphan in reversed(list(doc.Objects)):
        name = orphan.Name
        if name not in before_names and doc.getObject(name) is not None:
            try:
                doc.removeObject(name)
            except Exception as exc:
                App.Console.PrintLog(f"openskp: could not remove orphan object {name}: {exc}\n")

def _attach_annotation_obj(doc, group_fn, obj, stats, count_key):
    if obj is None:
        return
    try:
        group_fn().addObject(obj)
    except Exception as exc:
        try:
            doc.removeObject(obj.Name)
        except Exception as rm_exc:
            App.Console.PrintLog(f"openskp: could not remove unattached annotation {obj.Name}: {rm_exc}\n")
        stats[count_key] = max(0, stats.get(count_key, 0) - 1)
        _record_annotation_failure(stats, exc)

def _create_draft_text_obj(doc, txt, world_m13, stats, force_hidden=False, view_axes=None):
    if _is_unpositioned_text(txt):
        stats["texts_skipped_no_position"] = stats.get("texts_skipped_no_position", 0) + 1
        return None
    before_names = {o.Name for o in doc.Objects}
    switched = False
    prev_name = None
    try:
        switched, prev_name = _switch_active_doc(doc)
        import Draft

        lines = (txt.text or "").splitlines() or [txt.text]
        pos_in = _text_label_position_in(txt, world_m13, view_axes)
        anchor_in = _transform_inch_point(txt.point, world_m13) if txt.point is not None else pos_in
        pos_mm = App.Vector(*(c * INCH_TO_MM for c in pos_in))
        anchor_mm = App.Vector(*(c * INCH_TO_MM for c in anchor_in))
        kind = "leader_text" if (txt.point is not None and _text_leader(txt) is not None) else "point_text"

        placement = App.Placement(pos_mm, App.Rotation())
        try:
            obj = Draft.make_text(lines, placement=placement, screen=False)
        except TypeError:
            obj = Draft.make_text(lines, placement=placement)
        if obj is None:
            _cleanup_new_orphans(doc, before_names)
            return None
        obj.Label = lines[0][:60] or translate("OpenSKP", "Text")
        obj.addProperty("App::PropertyString", "SketchUpAnnotationKind", "SketchUp", "SketchUp text kind")
        obj.SketchUpAnnotationKind = kind
        obj.addProperty("App::PropertyVector", "SketchUpAnchorPoint", "SketchUp", "SketchUp leader anchor (mm)")
        obj.SketchUpAnchorPoint = anchor_mm
        if App.GuiUp and hasattr(obj, "ViewObject") and obj.ViewObject is not None:
            vo = obj.ViewObject
            if hasattr(vo, "FontSize"):
                try:
                    if float(vo.FontSize) < 10.0:
                        vo.FontSize = 35.0
                except Exception as exc:
                    App.Console.PrintLog(f"openskp: could not set text FontSize: {exc}\n")
        if txt.hidden or force_hidden:
            _hide_annotation_obj(obj)
        stats["texts_built"] += 1
        return obj
    except Exception as exc:
        _cleanup_new_orphans(doc, before_names)
        _record_annotation_failure(stats, exc)
        return None
    finally:
        try:
            _restore_active_doc(switched, prev_name)
        except Exception as exc:
            App.Console.PrintLog(f"openskp: could not restore active document after text creation: {exc}\n")

@contextlib.contextmanager
def _aligned_working_plane(p1_mm, p2_mm, plane_n):
    """Temporarily aligns Draft's active working plane to ``plane_n`` while
    creating a Draft linear dimension (#56), then restores the previous working
    plane verbatim.

    ``Draft.make_linear_dimension`` initializes ``obj.Normal`` from Draft's
    working plane and immediately attaches ``ViewProviderLinearDimension``,
    which runs ``attach() -> updateData("Start")``. Aligning the working plane
    beforehand ensures Draft draws the dimension directly in its real plane
    with no transient state where either the measured segment or the extension
    line is nearly parallel to ``obj.Normal`` (which caused
    ``DraftVecUtils.getPlaneRotation -> w.normalize()`` to fail with
    ``Cannot normalize null vector`` under non-XY or view-aligned working
    planes).

    When running headlessly or when no 3D view is active (for example, a
    Spreadsheet tab is in front or the target document is hidden), Draft has no
    view-bound working plane to align: yield ``None`` without calling
    ``WorkingPlane.get_working_plane()`` so we neither create nor overwrite
    ``App.draft_working_planes`` or ``App.DraftWorkingPlane``.
    """
    if not App.GuiUp:
        yield None
        return
    wp = None
    saved = None
    saved_auto = None
    has_auto = False
    mutated = False
    try:
        from draftutils import gui_utils
        import WorkingPlane

        get_view = getattr(gui_utils, "get_3d_view", None) or getattr(gui_utils, "get3DView", None)
        view = get_view() if callable(get_view) else None
        if view is not None:
            wp = WorkingPlane.get_working_plane(update=False)
            saved = (
                App.Vector(wp.u),
                App.Vector(wp.v),
                App.Vector(wp.axis),
                App.Vector(wp.position),
            )
            has_auto = hasattr(wp, "auto")
            if has_auto:
                saved_auto = wp.auto
            n_dir = App.Vector(plane_n)
            if n_dir.Length > 1e-12:
                n_dir.normalize()
                # Keep the horizontal reading direction close to the user's current
                # working plane when possible, falling back to the segment direction.
                proj_u = saved[0] - n_dir * saved[0].dot(n_dir)
                if proj_u.Length > 1e-6:
                    u_dir = proj_u.normalize()
                else:
                    seg = App.Vector(p2_mm - p1_mm)
                    seg = seg - n_dir * seg.dot(n_dir)
                    u_dir = seg.normalize() if seg.Length > 1e-9 else _fallback_perp_normal(n_dir)
                v_dir = n_dir.cross(u_dir)
                if v_dir.Length > 1e-9:
                    v_dir.normalize()
                    mutated = True
                    if has_auto:
                        wp.auto = False
                    wp.position = App.Vector(p1_mm)
                    wp.axis = n_dir
                    wp.u = u_dir
                    wp.v = v_dir
                    if hasattr(wp, "_update_old_plane"):
                        wp._update_old_plane()
    except Exception:
        if not mutated:
            wp = None
            saved = None
    try:
        yield wp
    finally:
        if mutated and wp is not None and saved is not None:
            try:
                wp.u, wp.v, wp.axis, wp.position = saved
                if has_auto:
                    wp.auto = saved_auto
                if hasattr(wp, "_update_old_plane"):
                    wp._update_old_plane()
            except Exception as exc:
                App.Console.PrintLog(f"openskp: could not restore Draft working plane: {exc}\n")


def _create_draft_dimension_obj(doc, dim, world_m13, stats, force_hidden=False):
    before_names = {o.Name for o in doc.Objects}
    switched = False
    prev_name = None
    try:
        geom = _dimension_geometry_mm(dim, world_m13)
        if geom is None:
            return None
        p1_mm, p2_mm, dimline_mm, plane_n = geom
        switched, prev_name = _switch_active_doc(doc)
        import Draft

        # Align Draft's working plane to plane_n so Draft draws the dimension
        # directly in its real plane with no passing state (#56).
        with _aligned_working_plane(p1_mm, p2_mm, plane_n):
            if hasattr(Draft, "make_linear_dimension"):
                obj = Draft.make_linear_dimension(p1_mm, p2_mm, dim_line=dimline_mm)
            else:
                obj = Draft.make_dimension(p1_mm, p2_mm, dimline_mm)
        if obj is None:
            _cleanup_new_orphans(doc, before_names)
            return None
        if hasattr(obj, "Normal"):
            cur_n = App.Vector(obj.Normal)
            if cur_n.Length <= 1e-9 or abs(cur_n.normalize().dot(plane_n)) < 1.0 - 1e-6:
                obj.Normal = plane_n
        dist_mm = (p2_mm - p1_mm).Length
        if hasattr(obj, "Distance"):
            try:
                obj.Distance = dist_mm
            except Exception as exc:
                App.Console.PrintLog(f"openskp: could not set dimension Distance: {exc}\n")
        draft_override = _draft_dimension_override(dim.text)
        obj.Label = _draft_dimension_label(dim.text, dist_mm)
        obj.addProperty("App::PropertyString", "SketchUpAnnotationKind", "SketchUp", "SketchUp dimension kind")
        obj.SketchUpAnnotationKind = "linear_dimension"
        obj.addProperty("App::PropertyString", "SketchUpTextOverride", "SketchUp", "SketchUp custom dimension text")
        obj.SketchUpTextOverride = dim.text or ""
        obj.addProperty("App::PropertyString", "SketchUpDraftOverride", "SketchUp", "Draft Override string ($dim)")
        obj.SketchUpDraftOverride = draft_override
        if App.GuiUp and hasattr(obj, "ViewObject") and obj.ViewObject is not None:
            vo = obj.ViewObject
            if draft_override and hasattr(vo, "Override"):
                try:
                    vo.Override = draft_override
                except Exception as exc:
                    App.Console.PrintLog(f"openskp: could not set dimension Override: {exc}\n")
            if hasattr(vo, "FontSize"):
                try:
                    if float(vo.FontSize) < 10.0:
                        vo.FontSize = 35.0
                except Exception as exc:
                    App.Console.PrintLog(f"openskp: could not set dimension FontSize: {exc}\n")
        if dim.hidden or force_hidden:
            _hide_annotation_obj(obj)
        stats["dimensions_built"] += 1
        return obj
    except Exception as exc:
        _cleanup_new_orphans(doc, before_names)
        _record_annotation_failure(stats, exc)
        return None
    finally:
        try:
            _restore_active_doc(switched, prev_name)
        except Exception as exc:
            App.Console.PrintLog(f"openskp: could not restore active document after dimension creation: {exc}\n")

def _build_subtree_has_annots(model, annots_by_def):
    """Returns the set of ``id(definition)`` whose own annotations or placed
    descendant definitions contain at least one text or dimension, in
    ``O(|definitions| + |instances|)``."""
    memo = {}

    def check(defn, visiting=frozenset()):
        did = id(defn)
        if did in memo:
            return memo[did]
        if did in visiting:
            return False
        texts, dims = annots_by_def.get(did, ((), ()))
        if texts or dims:
            memo[did] = True
            return True
        nxt = visiting | {did}
        for inst in defn.instances:
            child = model.definitions.get(inst.ref_idx)
            if child is not None and check(child, nxt):
                memo[did] = True
                return True
        memo[did] = False
        return False

    check(model.root)
    for d in model.definitions.values():
        check(d)
    return {did for did, has in memo.items() if has}

def _collect_world_annotations(
    definition,
    model,
    annots_by_def,
    world_m13,
    layer_name,
    buckets,
    visiting,
    defs_with_annots=None,
    counter=None,
    stats=None,
    hidden=False,
):
    """Walks ``definition``'s placed scene graph, accumulating ``(texts, dims)``
    in world space per SketchUp tag ``layer_name``, pruning subtrees without
    annotations and capping at ``_MAX_IMPORTED_ANNOTATIONS`` (#29). Below a
    placement hidden in SketchUp (or with ``hidden``) the key is
    ``_hidden_bucket(tag)``."""
    if defs_with_annots is None:
        defs_with_annots = _build_subtree_has_annots(model, annots_by_def)
    if counter is None:
        counter = [0]
    if id(definition) in visiting or id(definition) not in defs_with_annots:
        return

    texts, dims = annots_by_def.get(id(definition), ((), ()))
    for txt in texts:
        if counter[0] >= _MAX_IMPORTED_ANNOTATIONS:
            if stats is not None:
                stats["annotations_capped"] = stats.get("annotations_capped", 0) + 1
            continue
        t_layer = getattr(txt, "layer", "") or layer_name or "Layer0"
        if hidden:
            t_layer = _hidden_bucket(t_layer)
        buckets.setdefault(t_layer, ([], []))[0].append((txt, world_m13))
        counter[0] += 1
    for dim in dims:
        if counter[0] >= _MAX_IMPORTED_ANNOTATIONS:
            if stats is not None:
                stats["annotations_capped"] = stats.get("annotations_capped", 0) + 1
            continue
        d_layer = getattr(dim, "layer", "") or layer_name or "Layer0"
        if hidden:
            d_layer = _hidden_bucket(d_layer)
        buckets.setdefault(d_layer, ([], []))[1].append((dim, world_m13))
        counter[0] += 1

    if counter[0] >= _MAX_IMPORTED_ANNOTATIONS:
        return

    next_visiting = visiting | {id(definition)}
    for inst in definition.instances:
        child = model.definitions.get(inst.ref_idx)
        if child is None or id(child) not in defs_with_annots:
            continue
        if counter[0] >= _MAX_IMPORTED_ANNOTATIONS:
            if stats is not None:
                stats["annotations_capped"] = stats.get("annotations_capped", 0) + 1
            break
        child_layer = inst.layer or layer_name or "Layer0"
        child_m = _multiply_m13(world_m13, inst.matrix) if world_m13 is not None else list(inst.matrix)
        _collect_world_annotations(
            child, model, annots_by_def, child_m, child_layer, buckets, next_visiting, defs_with_annots, counter, stats,
            hidden=hidden or bool(inst.hidden),
        )

def _link_transform(m13):
    """Splits a 13-value instance matrix into what an App::Link can hold:
    ``(placement, scale_vector)``, the placement in millimetres, or ``None``
    when the 3x3 is not a rotation times a per-axis scale (a sheared
    placement, or a degenerate one with a zero axis).

    An App::Link applies its ScaleVector in the linked object's own axes,
    then its Placement, which is ``R @ diag(s)``: each column of the 3x3 is
    one rotated, scaled axis. So the scale factors are the column lengths
    and the rotation is the normalised columns, which must be orthogonal. A
    mirrored placement (negative determinant) puts the reflection into the
    x scale, keeping the rotation a rotation. The scale term at index 12 is
    folded in first, as in _to_freecad_matrix."""
    s = m13[12] if len(m13) > 12 else 1.0
    m = [v * s for v in m13[:12]]
    cols = [[m[j], m[3 + j], m[6 + j]] for j in range(3)]
    lengths = [math.sqrt(sum(c * c for c in col)) for col in cols]
    if min(lengths) <= 1e-12:
        return None
    unit = [[c / length for c in col] for col, length in zip(cols, lengths, strict=True)]
    for i in range(3):
        for j in range(i + 1, 3):
            if abs(sum(a * b for a, b in zip(unit[i], unit[j], strict=True))) > 1e-6:
                return None  # sheared: no rotation and per-axis scale gives this
    a, b, c = unit
    det = (a[0] * (b[1] * c[2] - b[2] * c[1])
           - a[1] * (b[0] * c[2] - b[2] * c[0])
           + a[2] * (b[0] * c[1] - b[1] * c[0]))
    # Three scales that differ only by rounding are made exactly equal. FreeCAD
    # keeps a link's uniform scale in its separate ``Scale`` property too, but
    # only if the three are the same to the last bit; otherwise ``Scale`` stays
    # 1. Saving rounds them to the same digits, and on opening FreeCAD then
    # takes ``Scale`` and resets the link to full size (freecad-openskp#62).
    if max(lengths) - min(lengths) <= 1e-9 * max(lengths):
        lengths = [lengths[0]] * 3
    if det < 0:
        lengths[0] = -lengths[0]
        unit[0] = [-v for v in unit[0]]
    rotation = App.Matrix(
        unit[0][0], unit[1][0], unit[2][0], m[9] * INCH_TO_MM,
        unit[0][1], unit[1][1], unit[2][1], m[10] * INCH_TO_MM,
        unit[0][2], unit[1][2], unit[2][2], m[11] * INCH_TO_MM,
        0.0, 0.0, 0.0, 1.0,
    )
    return App.Placement(rotation), App.Vector(*lengths)

def _set_layer_property(obj, layer_name):
    """Records the SketchUp tag an object stands for in its own
    ``SketchUpLayer`` property, which export reads back."""
    if not layer_name:
        return
    if "SketchUpLayer" not in obj.PropertiesList:
        obj.addProperty("App::PropertyString", "SketchUpLayer", "SketchUp",
                        "The SketchUp tag (layer) of this object; export writes it back")
    obj.SketchUpLayer = layer_name

def _set_instance_name_property(obj, instance_name):
    """Records the SketchUp instance name of a placed link (including ``""``
    when the instance was unnamed in SketchUp and ``obj.Label`` fell back to
    the definition's name) so export can write it back faithfully."""
    if instance_name is None:
        return
    if "SketchUpInstanceName" not in obj.PropertiesList:
        obj.addProperty("App::PropertyString", "SketchUpInstanceName", "SketchUp",
                        "The SketchUp instance name of this link; export writes it back")
    obj.SketchUpInstanceName = instance_name

def _shown_faces_on_hidden_tags(model, layer_id_to_name):
    """Faces that sit on a hidden tag themselves, not through the group or
    component holding them. FreeCAD has no visibility per face: they show."""
    hidden_tags = {layer.name for layer in model.layers if layer.hidden}
    if not hidden_tags:
        return 0
    return sum(
        1
        for definition in [model.root, *model.definitions.values()]
        for face in definition.faces.values()
        if not face.hidden and _resolve_face_tag(face, layer_id_to_name) in hidden_tags
    )

_LOSS_COUNTERS = ("faces_skipped", "faces_holes_filled", "edge_runs_skipped")

class _HierarchyImport:
    """Builds the document the way SketchUp organises the model (#5).

    - Every component definition becomes one ``App::Part`` in a hidden
      "SketchUp components" group: its own faces and loose edges as one
      Part::Feature, and an ``App::Link`` for every component or group placed
      inside it. Definitions that are not placed anywhere are included too.
      With ``assemblies=True`` (#22), a definition that contains other
      components or groups becomes a FreeCAD 1.x ``Assembly::AssemblyObject``
      instead (with an empty ``Assembly::JointGroup``, since SketchUp stores
      no joints), while leaf definitions stay ``App::Part``.
    - The model itself is an ``App::Part`` named after the file, with one
      group per SketchUp tag used at its top level; each holds the links of
      the top-level instances on that tag (and the model's own loose
      geometry, which is on Layer0). A tag hidden in SketchUp's Tags panel
      imports hidden.
    - A link carries the instance's placement, including non-uniform scale
      and mirroring (see _link_transform). A sheared placement cannot be a
      link: that instance is imported as a placed copy of the component's
      geometry instead, and counted in the statistics.
    - Paint inheritance: an unpainted face in a component takes the paint of
      the instance that places it. Where instances of one definition pass
      different paints to unpainted faces, each paint gets its own
      definition object, labelled with the material name, because a link
      shows its target's colours as they are.

    A tag on a nested instance is kept in that link's ``SketchUpLayer``
    property, and the link is hidden when the tag is; FreeCAD has no layers
    that cut across the hierarchy the way SketchUp's tags do.
    """

    def __init__(
        self,
        doc,
        model,
        stats,
        progress,
        title,
        assemblies=False,
        annotations=False,
        skp_parsed=None,
        filepath=None,
        skip_unplaced=False,
    ):
        self.doc = doc
        self.model = model
        self.skip_unplaced = bool(skip_unplaced)
        self.stats = stats
        self.progress = progress
        self.title = title
        self.assemblies = bool(assemblies)
        self.annotations = bool(annotations)
        self.layer_hidden = {layer.name: layer.hidden for layer in model.layers}
        self.parts = {}  # (id(definition), effective inherited material) -> App::Part / AssemblyObject
        self.built_definitions = set()  # id(definition)
        self.paint_memo = {}
        self.back_paint_memo = {}
        self.tex_subtree_memo = {}
        self.merged_cache = {}  # for sheared / mirrored placements, see _place
        self.components = None
        self.view_axes = _saved_view_axes(model)
        if self.annotations:
            try:
                self.annots_by_def = _extract_model_annotations(
                    model, skp_parsed, filepath=filepath, stats=stats
                )
                self.defs_with_annots = _build_subtree_has_annots(model, self.annots_by_def)
            except Exception as exc:
                _record_annotation_failure(stats, exc)
                self.annots_by_def, self.defs_with_annots = {}, set()
        else:
            self.annots_by_def, self.defs_with_annots = {}, set()

    # -- helpers ---------------------------------------------------------

    def _add(self, type_id, name, label):
        obj = self.doc.addObject(type_id, name)
        obj.Label = label
        return obj

    def _material_name(self, material_id):
        material = self.model.materials_by_id.get(material_id)
        if material is not None and material.name:
            return material.name
        return f"material {material_id}"

    def _passes_paint_down(self, definition, visiting=frozenset()):
        """Whether anything in this definition's subtree shows its placing
        instance's paint: an unpainted face, or an unpainted instance of a
        definition that does."""
        key = id(definition)
        if key in self.paint_memo:
            return self.paint_memo[key]
        if key in visiting:
            return False
        visiting = visiting | {key}
        result = any(face.material_id is None for face in definition.faces.values())
        if not result:
            for inst in definition.instances:
                child = self.model.definitions.get(inst.ref_idx)
                if child is not None and inst.material_id is None and self._passes_paint_down(child, visiting):
                    result = True
                    break
        self.paint_memo[key] = result
        return result

    def _passes_back_paint_down(self, definition, visiting=frozenset()):
        """Whether any face back side in this definition's subtree is unpainted
        and therefore inherits a textured paint from its placing instance."""
        key = id(definition)
        if key in self.back_paint_memo:
            return self.back_paint_memo[key]
        if key in visiting:
            return False
        visiting = visiting | {key}
        result = any(face.back_material_id is None for face in definition.faces.values())
        if not result:
            for inst in definition.instances:
                child = self.model.definitions.get(inst.ref_idx)
                if child is not None and inst.material_id is None and self._passes_back_paint_down(child, visiting):
                    result = True
                    break
        self.back_paint_memo[key] = result
        return result

    def _geometry(self, definition, inherited_material_id, label):
        tex_on = self.stats.get("_tex_ctx") is not None
        face_uvs = [] if tex_on else None
        soft_mids = [] if tex_on else None
        face_mats = []
        face_tags = []
        shapes, colors = _build_own_geometry(
            definition,
            self.model,
            self.stats,
            inherited_material_id,
            out_face_uvs=face_uvs,
            out_soft_midpoints=soft_mids,
            out_face_materials=face_mats,
            out_face_tags=face_tags,
        )
        if not shapes:
            return None
        compound = Part.makeCompound(shapes)
        if tex_on:
            self.stats["object_face_colors_pending"] = colors
            obj = _create_geometry_object(
                self.doc,
                "Geometry",
                label,
                compound,
                colors,
                self.stats,
                face_uvs=face_uvs,
                soft_midpoints=soft_mids,
                face_materials=face_mats,
                face_tags=face_tags,
            )
            self.stats.pop("object_face_colors_pending", None)
            self.stats["object_face_colors"][obj.Name] = colors
            return obj
        obj = self._add("Part::Feature", "Geometry", label)
        obj.Shape = compound
        _set_face_metadata_properties(obj, colors, face_mats, face_tags)
        self._apply_colors(obj, colors)
        return obj

    def _apply_colors(self, obj, colors):
        self.stats["object_face_colors"][obj.Name] = colors
        if App.GuiUp and len(colors) == obj.Shape.countElement("Face"):
            obj.ViewObject.DiffuseColor = colors

    @staticmethod
    def _hide(obj):
        obj.Visibility = False
        if App.GuiUp:
            obj.ViewObject.Visibility = False

    def _hide_as_in_sketchup(self, obj):
        """Hides ``obj`` and records that SketchUp's own Hide flag did it (not
        a tag), in ``SketchUpHidden``."""
        self._hide(obj)
        if "SketchUpHidden" not in obj.PropertiesList:
            obj.addProperty("App::PropertyBool", "SketchUpHidden", "SketchUp",
                            "Hidden in SketchUp itself (Edit > Hide), apart from its tag")
        obj.SketchUpHidden = True
        self.stats["hidden_in_sketchup"] = self.stats.get("hidden_in_sketchup", 0) + 1

    def _has_child_instances(self, definition):
        return any(self.model.definitions.get(inst.ref_idx) is not None for inst in definition.instances)

    # -- the hierarchy ---------------------------------------------------

    def component(self, definition, inherited_material_id, visiting=frozenset()):
        """The App::Part (or Assembly::AssemblyObject when ``self.assemblies``
        is enabled and ``definition`` contains nested instances) for
        ``definition`` as it looks when placed with ``inherited_material_id``
        passed down, built on first use."""
        tex_ctx = self.stats.get("_tex_ctx")
        passes = self._passes_paint_down(definition)
        if not passes and tex_ctx is not None and inherited_material_id in tex_ctx["mat_id_to_key"]:
            passes = self._passes_back_paint_down(definition)
        material_key = inherited_material_id if passes else None
        key = (id(definition), material_key)
        if key in self.parts:
            return self.parts[key]
        if key in visiting:
            return None  # a cycle in the instance graph
        name = definition.name or ("Group" if definition.is_group else "Component")
        label = name if material_key is None else f"{name} ({self._material_name(material_key)})"
        if self.assemblies and self._has_child_instances(definition):
            part = self._add("Assembly::AssemblyObject", "Assembly", label)
            part.Type = "Assembly"
            joints = part.newObject("Assembly::JointGroup", "Joints")
            joints.Label = translate("OpenSKP", "Joints")
            self.stats["assemblies"] += 1
        else:
            part = self._add("App::Part", "Component", label)
        self.components.addObject(part)
        self._hide(part)  # shown through its links, not at the origin
        self.parts[key] = part
        self.built_definitions.add(id(definition))
        self.stats["components"] += 1

        visible_def, hidden_def = _visible_and_hidden_faces(definition, self.stats)
        geometry = self._geometry(
            visible_def, material_key, translate("OpenSKP", "{name} geometry").format(name=label)
        )
        if geometry is not None:
            part.addObject(geometry)
        if hidden_def is not None:
            hidden_geometry = self._geometry(
                hidden_def,
                material_key,
                translate("OpenSKP", "{name} geometry (hidden in SketchUp)").format(name=label),
            )
            if hidden_geometry is not None:
                part.addObject(hidden_geometry)
                # A link to an App::Part draws each child as that child's own
                # Visibility says, so every link shows this hidden as well.
                self._hide_as_in_sketchup(hidden_geometry)
        annot_group = None

        def ensure_part_annot_group():
            nonlocal annot_group
            if annot_group is None:
                annot_group = _make_annotations_group(self.doc, translate("OpenSKP", "Annotations"))
                part.addObject(annot_group)
            return annot_group

        if self.annotations:
            try:
                def_texts, def_dims = self.annots_by_def.get(id(definition), ((), ()))
                for txt in def_texts:
                    if self.stats["texts_built"] + self.stats["dimensions_built"] >= _MAX_IMPORTED_ANNOTATIONS:
                        self.stats["annotations_capped"] = self.stats.get("annotations_capped", 0) + 1
                        continue
                    tobj = _create_draft_text_obj(self.doc, txt, None, self.stats, view_axes=self.view_axes)
                    _attach_annotation_obj(self.doc, ensure_part_annot_group, tobj, self.stats, "texts_built")
                for dim in def_dims:
                    if self.stats["texts_built"] + self.stats["dimensions_built"] >= _MAX_IMPORTED_ANNOTATIONS:
                        self.stats["annotations_capped"] = self.stats.get("annotations_capped", 0) + 1
                        continue
                    dobj = _create_draft_dimension_obj(self.doc, dim, None, self.stats)
                    _attach_annotation_obj(self.doc, ensure_part_annot_group, dobj, self.stats, "dimensions_built")
            except Exception as exc:
                _record_annotation_failure(self.stats, exc)
        for inst in definition.instances:
            placed = self._place(inst, material_key, visiting | {key})
            if placed is not None:
                part.addObject(placed)
                if inst.layer and self.layer_hidden.get(inst.layer, False):
                    self._hide(placed)
                if inst.hidden:
                    self._hide_as_in_sketchup(placed)
                if self.annotations and not _is_type(placed, "App::Link"):
                    try:
                        child = self.model.definitions.get(inst.ref_idx)
                        if child is not None and id(child) in self.defs_with_annots:
                            sheared_buckets = {}
                            counter = [self.stats["texts_built"] + self.stats["dimensions_built"]]
                            _collect_world_annotations(
                                child,
                                self.model,
                                self.annots_by_def,
                                list(inst.matrix),
                                inst.layer or "Layer0",
                                sheared_buckets,
                                visiting | {key},
                                self.defs_with_annots,
                                counter,
                                self.stats,
                            )
                            for s_key, (s_texts, s_dims) in sheared_buckets.items():
                                s_layer, s_hidden = _bucket_layer(s_key)
                                hide = bool(inst.hidden) or s_hidden or self.layer_hidden.get(s_layer, False)
                                for txt, wm in s_texts:
                                    tobj = _create_draft_text_obj(self.doc, txt, wm, self.stats, force_hidden=hide, view_axes=self.view_axes)
                                    _attach_annotation_obj(self.doc, ensure_part_annot_group, tobj, self.stats, "texts_built")
                                for dim, wm in s_dims:
                                    dobj = _create_draft_dimension_obj(self.doc, dim, wm, self.stats, force_hidden=hide)
                                    _attach_annotation_obj(self.doc, ensure_part_annot_group, dobj, self.stats, "dimensions_built")
                    except Exception as exc:
                        _record_annotation_failure(self.stats, exc)

        if self.progress is not None:
            self.progress.next()
        return part

    def _subtree_has_textured_face(self, definition, inherited_material_id, visiting=frozenset()):
        """Whether ``definition`` or any nested child under ``inherited_material_id``
        resolves at least one textured face side (so a negative-determinant
        placement must be imported as a placed copy rather than an ``App::Link``
        whose overriding ``SoShapeHints`` disables backface culling)."""
        tex_ctx = self.stats.get("_tex_ctx")
        if tex_ctx is None:
            return False
        mat_to_key = tex_ctx["mat_id_to_key"]
        inh_tex = inherited_material_id in mat_to_key
        mkey = (id(definition), inh_tex)
        if mkey in self.tex_subtree_memo:
            return self.tex_subtree_memo[mkey]
        if mkey in visiting:
            return False
        visiting = visiting | {mkey}
        result = False
        for face in definition.faces.values():
            fm = face.material_id if face.material_id is not None else inherited_material_id
            bm = face.back_material_id if face.back_material_id is not None else inherited_material_id
            if fm in mat_to_key or bm in mat_to_key:
                result = True
                break
        if not result:
            for inst in definition.instances:
                child = self.model.definitions.get(inst.ref_idx)
                if child is None:
                    continue
                cm = inst.material_id if inst.material_id is not None else inherited_material_id
                if self._subtree_has_textured_face(child, cm, visiting):
                    result = True
                    break
        self.tex_subtree_memo[mkey] = result
        return result

    def _place(self, inst, inherited_material_id, visiting):
        """An App::Link placing ``inst``, or a placed copy when its matrix is
        sheared (or mirrored with textured faces, #30); ``None`` when it
        references no definition."""
        child = self.model.definitions.get(inst.ref_idx)
        if child is None:
            return None
        child_material = inst.material_id if inst.material_id is not None else inherited_material_id
        label = inst.name or child.name or ("Group" if child.is_group else "Component")
        self.stats["placements"] += 1
        split = _link_transform(inst.matrix)
        if split is None:
            obj = self._placed_copy(inst, child, child_material, label, reason="sheared")
        elif (
            split[1].x * split[1].y * split[1].z < 0.0
            and self.stats.get("_tex_ctx") is not None
            and self._subtree_has_textured_face(child, child_material)
        ):
            obj = self._placed_copy(inst, child, child_material, label, reason="mirrored")
        else:
            target = self.component(child, child_material, visiting)
            if target is None:
                return None
            obj = self._add("App::Link", "Link", label)
            obj.LinkedObject = target
            placement, scale = split
            obj.Placement = placement
            if any(abs(v - 1.0) > 1e-12 for v in scale):
                obj.ScaleVector = scale
            _set_instance_name_property(obj, inst.name)
            self.stats["links"] += 1
        _set_layer_property(obj, inst.layer)
        return obj

    def _placed_copy(self, inst, child, child_material, label, reason="sheared"):
        """A sheared (or mirrored textured) placement: for sheared placements,
        stores the component's whole geometry as one compound (matching ``main``,
        including empty geometry on annotation-only sheared components); for
        mirrored textured placements (#30), preserves per-tag visibility and
        the placing instance's ``SketchUpInstanceName``."""
        tex_ctx = self.stats.get("_tex_ctx")
        scratch = {"faces_built": 0, "faces_skipped": 0, "placements": 0,
                   "edge_runs_built": 0, "edge_runs_skipped": 0, "arcs_built": 0,
                   "make_solids": self.stats.get("make_solids", False),
                   "fit_curved_surfaces": self.stats.get("fit_curved_surfaces", False),
                   "face_arcs_built": 0, "cylinders_built": 0, "cones_built": 0,
                   "spheres_built": 0, "curved_groups_unfitted": 0,
                   "_layer_id_to_name": self.stats.get("_layer_id_to_name") or {},
                   "_merged_face_meta_cache": self.stats.setdefault("_sheared_face_meta_cache", {})}
        if tex_ctx is not None:
            scratch["_tex_ctx"] = tex_ctx
            scratch["_merged_uv_cache"] = self.stats.setdefault("_sheared_uv_cache", {})
        buckets = _get_local_shape(child, self.model, scratch, self.merged_cache, frozenset(), None,
                                   child_material, "Layer0")
        uv_layer_map = (
            scratch["_merged_uv_cache"].get((id(child), child_material, "Layer0"), {})
            if tex_ctx is not None
            else {}
        )
        for key in _LOSS_COUNTERS:
            self.stats[key] = self.stats.get(key, 0) + scratch.get(key, 0)
        meta_layer_map = scratch["_merged_face_meta_cache"].get((id(child), child_material, "Layer0"), {})
        mat_fc = _to_freecad_matrix(inst.matrix)

        if reason == "mirrored":
            if not buckets:
                return None

            def _make_mirrored_tag_obj(bucket_key, obj_label):
                shape, layer_colors = buckets[bucket_key]
                l_uvs, l_soft = uv_layer_map.get(bucket_key, ([], []))
                l_mats, l_tags = meta_layer_map.get(bucket_key, ([], []))
                layer_name, hidden_in_skp = _bucket_layer(bucket_key)
                tag_comp = Part.makeCompound([shape])
                tag_comp.transformShape(mat_fc, False, True)
                xf_uvs = _transform_uv_records(l_uvs, inst.matrix, tag_comp.Faces)
                xf_soft = []
                for sm in l_soft[:8000]:
                    mp = mat_fc.multVec(App.Vector(sm[0], sm[1], sm[2]))
                    xf_soft.append((mp.x, mp.y, mp.z))
                colors_list = list(layer_colors)
                gobj = _create_geometry_object(
                    self.doc,
                    "PlacedCopy",
                    obj_label,
                    tag_comp,
                    colors_list,
                    self.stats,
                    face_uvs=xf_uvs,
                    soft_midpoints=xf_soft,
                    face_materials=list(l_mats),
                    face_tags=list(l_tags),
                )
                self.stats["object_face_colors"][gobj.Name] = colors_list
                eff_tag = (inst.layer or "Layer0") if layer_name == "Layer0" else layer_name
                _set_layer_property(gobj, eff_tag)
                if (
                    self.layer_hidden.get(layer_name, False)
                    or (layer_name == "Layer0" and inst.layer and self.layer_hidden.get(inst.layer, False))
                ):
                    self._hide(gobj)
                if hidden_in_skp:
                    self._hide_as_in_sketchup(gobj)
                return gobj

            mirrored_label = translate("OpenSKP", "{name} (mirrored copy)").format(name=label)
            if len(buckets) == 1 and next(iter(buckets)) == "Layer0":
                obj = _make_mirrored_tag_obj("Layer0", mirrored_label)
                _set_instance_name_property(obj, inst.name)
            else:
                obj = self._add("App::Part", "PlacedCopy", mirrored_label)
                _set_instance_name_property(obj, inst.name)
                for bucket_key in buckets:
                    gobj = _make_mirrored_tag_obj(bucket_key, f"{label} ({_bucket_label(bucket_key)})")
                    obj.addObject(gobj)
            self.stats["mirrored_copies"] = self.stats.get("mirrored_copies", 0) + 1
            return obj

        def _sheared_copy(keys, copy_label):
            shapes, colors, raw_uvs, raw_soft, raw_mats, raw_tags = [], [], [], [], [], []
            for layer_name in keys:
                shape, layer_colors = buckets[layer_name]
                shapes.append(shape)
                colors.extend(layer_colors)
                l_mats, l_tags = meta_layer_map.get(layer_name, ([], []))
                raw_mats.extend(l_mats)
                raw_tags.extend(l_tags)
                if tex_ctx is not None:
                    l_uvs, l_soft = uv_layer_map.get(layer_name, ([], []))
                    raw_uvs.extend(l_uvs)
                    raw_soft.extend(l_soft)
            compound = Part.makeCompound(shapes)
            compound.transformShape(mat_fc, False, True)
            if tex_ctx is not None:
                xf_uvs = _transform_uv_records(raw_uvs, inst.matrix, compound.Faces)
                xf_soft = []
                for sm in raw_soft[:8000]:
                    mp = mat_fc.multVec(App.Vector(sm[0], sm[1], sm[2]))
                    xf_soft.append((mp.x, mp.y, mp.z))
                copy = _create_geometry_object(
                    self.doc,
                    "PlacedCopy",
                    copy_label,
                    compound,
                    colors,
                    self.stats,
                    face_uvs=xf_uvs,
                    soft_midpoints=xf_soft,
                    face_materials=raw_mats,
                    face_tags=raw_tags,
                )
                self.stats["object_face_colors"][copy.Name] = colors
            else:
                copy = self._add("Part::Feature", "PlacedCopy", copy_label)
                copy.Shape = compound
                _set_face_metadata_properties(copy, colors, raw_mats, raw_tags)
                self._apply_colors(copy, colors)
            return copy

        copy_label = translate("OpenSKP", "{name} (sheared copy)").format(name=label)
        hidden_keys = [k for k in buckets if _bucket_layer(k)[1]]
        if not hidden_keys:
            obj = _sheared_copy(list(buckets), copy_label)
        else:
            visible_keys = [k for k in buckets if not _bucket_layer(k)[1]]
            obj = self._add("App::Part", "PlacedCopy", copy_label)
            if visible_keys:
                obj.addObject(
                    _sheared_copy(visible_keys, translate("OpenSKP", "{name} geometry").format(name=copy_label))
                )
            hidden_copy = _sheared_copy(
                hidden_keys,
                translate("OpenSKP", "{name} geometry (hidden in SketchUp)").format(name=copy_label),
            )
            obj.addObject(hidden_copy)
            self._hide_as_in_sketchup(hidden_copy)
        self.stats["sheared_copies"] += 1
        App.Console.PrintWarning(
            f"openskp: {label!r} is placed with a sheared transformation, which a link cannot hold; "
            "imported as a placed copy of its geometry\n"
        )
        return obj

    def run(self):
        self.components = self._add(
            "App::DocumentObjectGroup",
            "SketchUpComponents",
            translate("OpenSKP", "SketchUp components"),
        )
        self.components.addProperty(
            "App::PropertyBool", "SketchUpDefinitions", "SketchUp",
            "Holds the component definitions; export reaches them only through their links")
        self.components.SketchUpDefinitions = True
        self._hide(self.components)

        model_part = self._add("App::Part", "SketchUpModel", self.title)
        groups = {}
        annot_groups = {}

        def layer_group(layer_name):
            if layer_name not in groups:
                group = self._add("App::DocumentObjectGroup", "Tag", layer_name)
                _set_layer_property(group, layer_name)
                model_part.addObject(group)
                if self.layer_hidden.get(layer_name, False):
                    self._hide(group)
                    self.stats["hidden_layers"] += 1
                groups[layer_name] = group
            return groups[layer_name]

        def tag_annotations_group(layer_name):
            if layer_name not in annot_groups:
                parent_tag = layer_group(layer_name)
                agrp = _make_annotations_group(self.doc, translate("OpenSKP", "Annotations"), layer_name=layer_name)
                parent_tag.addObject(agrp)
                if self.layer_hidden.get(layer_name, False):
                    self._hide(agrp)
                annot_groups[layer_name] = agrp
            return annot_groups[layer_name]

        root = self.model.root
        visible_root, hidden_root = _visible_and_hidden_faces(root, self.stats)
        geometry = self._geometry(
            visible_root, None, translate("OpenSKP", "{name} geometry").format(name=self.title)
        )
        if geometry is not None:
            layer_group("Layer0").addObject(geometry)
        if hidden_root is not None:
            hidden_geometry = self._geometry(
                hidden_root,
                None,
                translate("OpenSKP", "{name} geometry (hidden in SketchUp)").format(name=self.title),
            )
            if hidden_geometry is not None:
                layer_group("Layer0").addObject(hidden_geometry)
                self._hide_as_in_sketchup(hidden_geometry)
        if self.annotations:
            try:
                root_texts, root_dims = self.annots_by_def.get(id(root), ((), ()))
                for txt in root_texts:
                    if self.stats["texts_built"] + self.stats["dimensions_built"] >= _MAX_IMPORTED_ANNOTATIONS:
                        self.stats["annotations_capped"] = self.stats.get("annotations_capped", 0) + 1
                        continue
                    t_layer = getattr(txt, "layer", "") or "Layer0"
                    hide = self.layer_hidden.get(t_layer, False)
                    tobj = _create_draft_text_obj(self.doc, txt, None, self.stats, force_hidden=hide, view_axes=self.view_axes)
                    _attach_annotation_obj(self.doc, lambda l=t_layer: tag_annotations_group(l), tobj, self.stats, "texts_built")
                for dim in root_dims:
                    if self.stats["texts_built"] + self.stats["dimensions_built"] >= _MAX_IMPORTED_ANNOTATIONS:
                        self.stats["annotations_capped"] = self.stats.get("annotations_capped", 0) + 1
                        continue
                    d_layer = getattr(dim, "layer", "") or "Layer0"
                    hide = self.layer_hidden.get(d_layer, False)
                    dobj = _create_draft_dimension_obj(self.doc, dim, None, self.stats, force_hidden=hide)
                    _attach_annotation_obj(self.doc, lambda l=d_layer: tag_annotations_group(l), dobj, self.stats, "dimensions_built")
            except Exception as exc:
                _record_annotation_failure(self.stats, exc)
        for inst in root.instances:
            placed = self._place(inst, None, frozenset())
            if placed is None:
                continue
            layer = inst.layer or "Layer0"
            layer_group(layer).addObject(placed)
            if self.layer_hidden.get(layer, False):
                self._hide(placed)
            if inst.hidden:
                self._hide_as_in_sketchup(placed)
            if self.annotations and not _is_type(placed, "App::Link"):
                try:
                    child = self.model.definitions.get(inst.ref_idx)
                    if child is not None and id(child) in self.defs_with_annots:
                        sheared_buckets = {}
                        counter = [self.stats["texts_built"] + self.stats["dimensions_built"]]
                        _collect_world_annotations(
                            child,
                            self.model,
                            self.annots_by_def,
                            list(inst.matrix),
                            layer,
                            sheared_buckets,
                            frozenset(),
                            self.defs_with_annots,
                            counter,
                            self.stats,
                        )
                        for s_key, (s_texts, s_dims) in sheared_buckets.items():
                            s_layer, s_hidden = _bucket_layer(s_key)
                            hide = bool(inst.hidden) or s_hidden or self.layer_hidden.get(s_layer, False)
                            for txt, wm in s_texts:
                                tobj = _create_draft_text_obj(self.doc, txt, wm, self.stats, force_hidden=hide, view_axes=self.view_axes)
                                _attach_annotation_obj(self.doc, lambda l=s_layer: tag_annotations_group(l), tobj, self.stats, "texts_built")
                            for dim, wm in s_dims:
                                dobj = _create_draft_dimension_obj(self.doc, dim, wm, self.stats, force_hidden=hide)
                                _attach_annotation_obj(self.doc, lambda l=s_layer: tag_annotations_group(l), dobj, self.stats, "dimensions_built")
                except Exception as exc:
                    _record_annotation_failure(self.stats, exc)

        # Components that are defined in the file but not placed anywhere
        # (#5: "this would also allow recovering any Components that are not
        # placed anywhere"). Groups and images only exist where placed.
        for definition in () if self.skip_unplaced else self.model.definitions.values():
            if id(definition) in self.built_definitions or definition is root:
                continue
            if definition.is_group or getattr(definition, "is_image", False):
                continue
            def_texts, def_dims = self.annots_by_def.get(id(definition), ((), ()))
            if (
                not definition.faces
                and not definition.instances
                and not getattr(definition, "edges", None)
                and not def_texts
                and not def_dims
            ):
                continue
            self.component(definition, None)
            self.stats["unplaced_components"] += 1

        self.stats["layers"] = len(groups)
        self.stats["model_part"] = model_part.Name
        self.stats["components_group"] = self.components.Name
        return model_part

class _CapturedWarnings(logging.Handler):
    """Collects warnings the openskp library logs while opening or parsing a
    file (such as a classic .skp whose root entity list stopped early,
    openskp#552), deduplicated in order so FreeCAD's Report view shows them."""

    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.messages = []

    def emit(self, record):
        message = record.getMessage()
        if message not in self.messages:
            self.messages.append(message)

class _capture_library_warnings:
    def __enter__(self):
        self.handler = _CapturedWarnings()
        self._logger = logging.getLogger("openskp")
        self._saved_level = self._logger.level
        if self._logger.getEffectiveLevel() > logging.WARNING:
            self._logger.setLevel(logging.WARNING)
        self._logger.addHandler(self.handler)
        return self.handler.messages

    def __exit__(self, *exc_info):
        self._logger.removeHandler(self.handler)
        self._logger.setLevel(self._saved_level)
        return False

def _reconcile_partial_read_warnings(model, filepath, library_warnings):
    """Returns ``unread_root_entities`` and ensures ``library_warnings`` starts
    with a clear partial-read message whenever any root entities were dropped."""
    unread = int(model.unread_root_entities or 0)
    if not unread:
        for message in library_warnings:
            if "read only in part" in message:
                match = re.search(r"\((\d+)\s+unread\)", message)
                if match:
                    unread = int(match.group(1))
                    break
    if unread > 0 and not any("read only in part" in m for m in library_warnings):
        library_warnings.insert(
            0,
            f"{os.path.basename(filepath)} was read only in part "
            f"({unread} root entities could not be read and were dropped)",
        )
    else:
        library_warnings.sort(key=lambda m: 0 if "read only in part" in m else 1)
    return unread

_LARGE_HIERARCHY_DEFINITION_THRESHOLD = 1000

def import_skp(
    filepath,
    doc=None,
    merge=None,
    solids=None,
    assemblies=None,
    curved_surfaces=None,
    annotations=None,
    textures=None,
):
    """Import a .skp file into a FreeCAD document, returning the document.

    Two layouts:

    - **Component hierarchy** (the default below 1,000 placed definitions, or when
      ``merge=False``): one object per component definition and a link per
      placement, the way SketchUp organises the model; see _HierarchyImport.
    - **Merged** (automatic at 1,000+ placed definitions when ``MergeOnImport`` is
      unset, or when ``merge=True``): one Part::Feature compound per SketchUp
      tag; see _import_merged. Lighter for a very large model, where
      thousands of definitions would each become an object.

    ``merge=None`` checks the ``MergeOnImport`` preference (Tools > Edit
    parameters, BaseApp/Preferences/Mod/OpenSKP): an explicit ``true`` or
    ``false`` always wins; when unset, models that place fewer than 1,000 definitions (or when
    assemblies are requested via ``ImportAssemblies`` or ``assemblies=True``)
    keep the component hierarchy and models that place 1,000 or more switch
    to the merged layout automatically (#38). Definitions the file holds but
    does not place are not counted, and when they bring the total to 1,000 or
    more they are left out of the automatic layout (#79). An explicit ``merge=True``
    or ``merge=False`` argument always wins over all of these.

    ``solids=True`` sews each component's own faces and turns every closed
    shell into a solid (#21); faces that close no volume stay faces. In
    either layout. ``solids=None`` reads the ``MakeSolids`` preference
    (False unless set).

    ``assemblies=True`` builds every definition that contains other
    components or groups as a FreeCAD 1.x ``Assembly::AssemblyObject``
    instead of an ``App::Part`` (#22), while leaf parts stay ``App::Part``;
    falls back to ``App::Part`` when FreeCAD's Assembly module is not
    available. ``assemblies=None`` reads the ``ImportAssemblies`` preference
    (False unless set).

    ``curved_surfaces=True`` groups faces joined by soft or smooth edges and
    replaces cylinders and cones/frustums recognised from ``Definition.arcs``
    and fitted spheres/domes with true ``Part.Cylinder`` / ``Part.Cone`` /
    ``Part.Sphere`` faces (leaving non-fitting groups faceted), and imports
    circles and circular arcs bounding flat faces as true FreeCAD circle/arc
    edges (#18). ``curved_surfaces=None`` reads the ``FitCurvedSurfaces``
    preference (False unless set).

    ``annotations=True`` imports SketchUp leader texts, screen texts, and
    linear dimensions as Draft ``Text`` and ``LinearDimension`` objects inside
    an ``Annotations`` group per tag (and inside each component's part in the
    hierarchy layout, #29). ``annotations=None`` reads the ``ImportAnnotations``
    preference (True unless set to ``false``).

    ``textures=True`` promotes only geometry objects that carry at least one
    textured face to ``Part::FeaturePython`` with a Coin3D ``"Textured"``
    display mode, storing each unique texture image once per document and
    computing UVs via ``openskp``'s ``face_uv_basis`` and ``compute_face_uv``
    (#30). ``textures=None`` reads the ``ImportTextures`` preference (False
    unless set). When False, the imported document is identical to a plain
    solid-colour import (no proxy objects and no extra properties).

    Each face's resolved color/opacity (its own paint, or whatever an
    ancestor group/component painted itself with, or a neutral default)
    is applied as ViewObject.DiffuseColor, one entry per Shape.Faces -
    only when running under the real GUI, since ViewObject doesn't exist
    under headless freecadcmd (the colours are in ``last_import_stats``
    either way).
    """
    return _import_skp_impl(
        filepath,
        doc=doc,
        merge=merge,
        solids=solids,
        assemblies=assemblies,
        curved_surfaces=curved_surfaces,
        annotations=annotations,
        textures=textures,
        create_doc_name=None,
    )


def _import_skp_impl(
    filepath,
    doc=None,
    merge=None,
    solids=None,
    assemblies=None,
    curved_surfaces=None,
    annotations=None,
    textures=None,
    create_doc_name=None,
):
    global last_import_stats

    openskp_mod = _require_openskp()

    if solids is None:
        solids = _bool_preference("MakeSolids")
    if assemblies is None:
        assemblies = _bool_preference("ImportAssemblies")
    if curved_surfaces is None:
        curved_surfaces = _bool_preference("FitCurvedSurfaces")
    if annotations is None:
        annotations = _bool_preference("ImportAnnotations")
    if textures is None:
        textures = _bool_preference("ImportTextures")

    # Parse before creating a new document or opening an undo transaction so a
    # damaged or missing file leaves no empty document behind.
    App.Console.PrintMessage(
        f"openskp: parsing {os.path.basename(filepath)} "
        "(can take a while for a large file - this is real work, not a hang)...\n"
    )
    t0 = time.time()
    with _capture_library_warnings() as library_warnings:
        skp = openskp_mod.SkpFile.open(filepath)
        model = skp.parse()
    unread_root_entities = _reconcile_partial_read_warnings(model, filepath, library_warnings)
    for message in library_warnings:
        App.Console.PrintWarning(f"openskp: {message}\n")

    num_definitions = len(model.definitions)
    num_placed = _placed_definition_count(model)
    merge, layout_reason = _resolve_import_layout(
        merge, num_placed, assemblies_requested=bool(assemblies)
    )
    # The merged layout never builds components that are not placed. When a file
    # gets the hierarchy only because most of its definitions are unplaced, leave
    # them out here too: thousands of unused parts would cost more than the model.
    skip_unplaced = (
        not merge
        and layout_reason == "automatic"
        and num_definitions >= _LARGE_HIERARCHY_DEFINITION_THRESHOLD
    )
    if skip_unplaced:
        App.Console.PrintMessage(
            f"openskp: {os.path.basename(filepath)} has {num_definitions} component/group "
            f"definitions but places only {num_placed}; the unplaced ones are not imported. "
            "To import them too, pass merge=False or set MergeOnImport to false\n"
        )
    layout_name = "merged" if merge else "hierarchy"
    auto_merged = bool(merge and layout_reason == "automatic")
    if auto_merged:
        App.Console.PrintMessage(
            f"openskp: {os.path.basename(filepath)} places {num_placed} component/group "
            "definitions; imported in the merged layout automatically for speed. To keep the "
            "component hierarchy instead, set MergeOnImport to false (Tools > Edit parameters > "
            "BaseApp/Preferences/Mod/OpenSKP) or pass merge=False\n"
        )

    use_assemblies = False
    if assemblies and not merge:
        if _assembly_available():
            use_assemblies = True
        else:
            App.Console.PrintWarning(
                "openskp: FreeCAD Assembly module is not available; "
                "importing components as App::Part instead\n"
            )

    use_annotations = False
    if annotations:
        if _draft_available():
            use_annotations = True
        else:
            App.Console.PrintWarning(
                "openskp: FreeCAD Draft module is not available; skipping text and dimension annotations\n"
            )

    large_hierarchy = not merge and num_definitions >= _LARGE_HIERARCHY_DEFINITION_THRESHOLD
    if large_hierarchy:
        App.Console.PrintWarning(
            f"openskp: {os.path.basename(filepath)} has {num_definitions} component/group "
            "definitions; the component hierarchy creates ~8+ FreeCAD objects per definition, "
            "which can use several gigabytes in the GUI. For faster, lighter imports on large "
            "models, set MergeOnImport (Tools > Edit parameters > BaseApp/Preferences/Mod/OpenSKP) "
            "or pass merge=True\n"
        )
    App.Console.PrintMessage(f"openskp: parsed in {time.time() - t0:.1f}s, building geometry...\n")

    created_doc = False
    if create_doc_name is not None:
        doc = App.newDocument(create_doc_name)
        doc.Label = create_doc_name
        created_doc = True
    elif doc is None:
        doc = App.ActiveDocument
        if doc is None:
            doc = App.newDocument("SketchUpImport")
            created_doc = True

    doc_name = doc.Name
    doc_uid = _doc_uid(doc)
    before_names = {o.Name for o in doc.Objects}

    t0 = time.time()
    stats = {
        "faces_built": 0, "faces_skipped": 0, "faces_holes_filled": 0, "placements": 0,
        "edge_runs_built": 0, "edge_runs_skipped": 0, "arcs_built": 0,
        "hidden_layers": 0, "hidden_in_sketchup": 0, "merged": bool(merge),
        "layout": layout_name, "layout_reason": layout_reason,
        "auto_merged": auto_merged,
        "make_solids": bool(solids), "solids_built": 0, "faces_left_open": 0,
        "import_assemblies": bool(assemblies), "assemblies": 0,
        "fit_curved_surfaces": bool(curved_surfaces), "face_arcs_built": 0,
        "cylinders_built": 0, "cones_built": 0, "spheres_built": 0,
        "curved_groups_unfitted": 0,
        "import_annotations": bool(annotations),
        "texts_built": 0, "dimensions_built": 0,
        "texts_skipped_no_position": 0,
        "constrained_dimensions_skipped": 0,
        "dimensions_skipped_unresolved": 0,
        "annotations_capped": 0,
        "annotation_failures": 0,
        "import_textures": bool(textures),
        "textures_loaded": 0,
        "textured_materials": 0,
        "textured_objects": 0,
        "textures_failed": 0,
        "unread_root_entities": unread_root_entities,
        "warnings": list(library_warnings),
        "large_hierarchy_warning": large_hierarchy,
    }
    last_import_stats = stats

    # FreeCAD's own native progress bar (the same Base.ProgressIndicator
    # its Draft/DXF importer uses) - visible in the GUI's status bar
    # during the build phase, so a multi-minute import on a large file
    # shows real, moving progress instead of looking frozen. Total step
    # count is an upper bound (every definition in the file, not just the
    # ones actually reachable from the placed scene graph) since the
    # exact reachable count isn't known without doing the walk first -
    # close enough for a progress indicator, not exact enough to promise
    # a precise percentage.
    progress = None
    if App.GuiUp:
        progress = App.Base.ProgressIndicator()
        progress.start(translate("OpenSKP", "Building SketchUp geometry..."), max(1, len(model.definitions) + 1))

    saved_gui_selection = None
    if App.GuiUp and use_annotations:
        try:
            import FreeCADGui as Gui

            saved_gui_selection = []
            for dname in list(App.listDocuments()):
                for sel_obj in Gui.Selection.getSelectionEx(dname):
                    subs = tuple(getattr(sel_obj, "SubElementNames", None) or ())
                    saved_gui_selection.append((dname, sel_obj.ObjectName, subs))
        except Exception:
            saved_gui_selection = None

    skp_parsed = getattr(skp, "_parsed", None)
    stats["_layer_id_to_name"] = (skp_parsed or {}).get("layer_id_to_name") or {}
    stats["faces_on_hidden_tags"] = _shown_faces_on_hidden_tags(model, stats["_layer_id_to_name"])

    opened_tx = False
    if not _has_active_transaction(doc):
        doc.openTransaction(translate("OpenSKP", "Import SketchUp"))
        opened_tx = True

    try:
        if textures:
            stats["_tex_ctx"] = _prepare_model_textures(model, filepath, stats, doc=doc)
        if merge:
            built = _import_merged(
                doc,
                model,
                stats,
                progress,
                annotations=use_annotations,
                skp_parsed=skp_parsed,
                filepath=filepath,
            )
        else:
            stats.update({"components": 0, "links": 0, "sheared_copies": 0,
                          "unplaced_components": 0, "object_face_colors": {}})
            title = os.path.splitext(os.path.basename(filepath))[0] or translate("OpenSKP", "SketchUp model")
            _HierarchyImport(
                doc,
                model,
                stats,
                progress,
                title,
                assemblies=use_assemblies,
                annotations=use_annotations,
                skp_parsed=skp_parsed,
                filepath=filepath,
                skip_unplaced=skip_unplaced,
            ).run()
            built = stats["components"]

        tex_ctx_done = stats.pop("_tex_ctx", None)
        if textures and tex_ctx_done is not None:
            try:
                _finalize_import_texture_store(doc, tex_ctx_done)
            except Exception as exc:
                pack_msg = (
                    f"{os.path.basename(filepath)}: failed to write texture pack "
                    f"({type(exc).__name__}: {exc})"
                )
                stats["warnings"].append(pack_msg)
                App.Console.PrintWarning(f"openskp: {pack_msg}\n")
            if isinstance(tex_ctx_done, dict):
                tex_ctx_done.clear()
        _ACTIVE_IMPORT_TEX_CTX_BY_DOC.pop(doc_uid, None)
        doc.recompute()
        if opened_tx:
            doc.commitTransaction()
            opened_tx = False
    except BaseException:
        _ACTIVE_IMPORT_TEX_CTX_BY_DOC.pop(doc_uid, None)
        if opened_tx:
            try:
                doc.abortTransaction()
            except Exception as abort_exc:
                App.Console.PrintLog(f"openskp: could not abort failed import transaction: {abort_exc}\n")
            opened_tx = False
        if created_doc:
            try:
                if doc_name in App.listDocuments():
                    App.closeDocument(doc_name)
            except Exception as close_exc:
                App.Console.PrintLog(f"openskp: could not close failed import document {doc_name}: {close_exc}\n")
        else:
            # Fallback for documents with UndoMode == 0 (e.g. headless freecadcmd
            # or user-disabled undo), where abortTransaction() is a no-op.
            _cleanup_new_orphans(doc, before_names)
        raise
    finally:
        tex_ctx_rem = stats.pop("_tex_ctx", None)
        if isinstance(tex_ctx_rem, dict):
            tex_ctx_rem.clear()
        _ACTIVE_IMPORT_TEX_CTX_BY_DOC.pop(doc_uid, None)
        stats.pop("_merged_uv_cache", None)
        stats.pop("_sheared_uv_cache", None)
        stats.pop("_merged_face_meta_cache", None)
        stats.pop("_sheared_face_meta_cache", None)
        stats.pop("_layer_id_to_name", None)
        skp = None
        model = None
        skp_parsed = None
        if progress is not None:
            progress.stop()
        if App.GuiUp and use_annotations:
            try:
                import FreeCADGui as Gui

                Gui.Selection.clearSelection()
                for dname, oname, subs in saved_gui_selection or ():
                    if dname in App.listDocuments() and App.getDocument(dname).getObject(oname) is not None:
                        if subs:
                            for sub in subs:
                                Gui.Selection.addSelection(dname, oname, sub)
                        else:
                            Gui.Selection.addSelection(dname, oname)
            except Exception as exc:
                App.Console.PrintLog(f"openskp: could not restore GUI selection after import: {exc}\n")

    lost = []
    if stats["faces_skipped"]:
        lost.append(f"skipped {stats['faces_skipped']} face(s)")
    if stats["faces_holes_filled"]:
        lost.append(f"filled the holes of {stats['faces_holes_filled']} face(s)")
    if stats["edge_runs_skipped"]:
        lost.append(f"skipped {stats['edge_runs_skipped']} loose line(s) or arc(s)")
    if stats["faces_on_hidden_tags"]:
        lost.append(f"shows {stats['faces_on_hidden_tags']} face(s) that are on a hidden tag")
    if stats["constrained_dimensions_skipped"]:
        lost.append(f"skipped {stats['constrained_dimensions_skipped']} axis-constrained dimension(s)")
    if stats["dimensions_skipped_unresolved"]:
        lost.append(f"skipped {stats['dimensions_skipped_unresolved']} dimension(s) with unresolved endpoints")
    if stats["texts_skipped_no_position"]:
        lost.append(f"skipped {stats['texts_skipped_no_position']} text(s) without a 3D position")
    if stats["annotations_capped"]:
        lost.append(
            f"capped imported annotations at {_MAX_IMPORTED_ANNOTATIONS} "
            f"(skipped {stats['annotations_capped']} additional placement(s))"
        )
    err_detail = stats.pop("_first_annotation_error", "error")
    if stats["annotation_failures"]:
        lost.append(f"failed to create {stats['annotation_failures']} annotation(s) ({err_detail})")
    tex_details = stats.pop("_failed_texture_details", ())
    if stats["textures_failed"]:
        preview = ", ".join(tex_details[:3])
        if len(tex_details) > 3:
            preview += f", +{len(tex_details) - 3} more"
        lost.append(
            f"failed to read {stats['textures_failed']} texture(s)"
            + (f" ({preview})" if preview else "")
            + ", affected faces use solid colours"
        )
    if lost:
        msg = f"{os.path.basename(filepath)}: not everything was imported: {'; '.join(lost)}"
        stats["warnings"].append(msg)
        App.Console.PrintWarning(f"openskp: {msg}\n")

    common = (
        f"({stats['faces_built']} source faces, {stats['faces_skipped']} skipped; "
        f"{stats.get('faces_triangulated', 0)} non-planar faces triangulated into "
        f"{stats.get('triangles_built', 0)} triangles; "
        f"{stats['edge_runs_built']} loose-edge runs, {stats['edge_runs_skipped']} skipped)"
    )
    if solids:
        common += (f"; {stats['solids_built']} solids, {stats['faces_left_open']} faces "
                   "closing no volume left as faces")
    if curved_surfaces:
        common += (
            f"; {stats['cylinders_built']} cylinders, {stats['cones_built']} cones, "
            f"{stats['spheres_built']} spheres, "
            f"{stats['curved_groups_unfitted']} smoothed groups left faceted, "
            f"{stats['face_arcs_built']} circle/arc face edges"
        )
    if textures:
        common += (
            f"; {stats['textures_loaded']} textures ({stats['textured_objects']} textured objects"
            + (f", {stats['textures_failed']} failed)" if stats["textures_failed"] else ")")
        )
    annot_skipped_total = (
        stats["texts_skipped_no_position"]
        + stats["constrained_dimensions_skipped"]
        + stats["dimensions_skipped_unresolved"]
        + stats["annotations_capped"]
    )
    if stats["texts_built"] or stats["dimensions_built"] or annot_skipped_total or stats["annotation_failures"]:
        common += f"; {stats['texts_built']} texts, {stats['dimensions_built']} dimensions"
        if annot_skipped_total:
            common += f" ({annot_skipped_total} annotations skipped)"
        if stats["annotation_failures"]:
            common += f" ({stats['annotation_failures']} annotation failures)"
    if unread_root_entities > 0:
        common += f"; {unread_root_entities} unread root entities"
    if stats.get("hidden_in_sketchup"):
        common += f"; {stats['hidden_in_sketchup']} objects hidden as in SketchUp"
    if merge:
        App.Console.PrintMessage(
            f"openskp: {built} unique definitions built in {time.time() - t0:.1f}s {common}, "
            f"{stats['placements']} instances placed; {stats['layers']} layers "
            f"({stats['hidden_layers']} hidden)\n"
        )
    else:
        comp_summary = (
            f"{stats['components']} components ({stats['assemblies']} assemblies)"
            if assemblies
            else f"{stats['components']} components"
        )
        App.Console.PrintMessage(
            f"openskp: {comp_summary} built in {time.time() - t0:.1f}s {common}, "
            f"{stats['links']} links, {stats['sheared_copies']} sheared copies, "
            f"{stats['unplaced_components']} unplaced components; {stats['layers']} tags at the top level "
            f"({stats['hidden_layers']} hidden)\n"
        )
    return doc

def _import_merged(doc, model, stats, progress, annotations=False, skp_parsed=None, filepath=None):
    """One Part::Feature compound per distinct SketchUp layer/tag actually
    used by the file (walked through the full scene graph, definitions
    resolved and cached, each unique (definition, layer, paint) context
    built exactly once) - not one single object for the whole file, so
    that a layer switched off in SketchUp's own Tags panel can import
    already hidden (ViewObject.Visibility) and toggled independently of
    the rest of the model, the same way FreeCAD's own Std_ToggleVisibility
    already works object-by-object. Object internal Names are sanitized/
    de-duplicated by FreeCAD itself; each object's Label is set to the
    real, human-readable layer name. Returns the number of unique
    definitions built."""
    shape_cache: dict = {}
    root_buckets = _get_local_shape(model.root, model, stats, shape_cache, frozenset(), progress)
    root_uv_map = (
        stats.get("_merged_uv_cache", {}).get((id(model.root), None, "Layer0"), {})
        if stats.get("_tex_ctx") is not None
        else None
    )
    root_meta_map = stats.get("_merged_face_meta_cache", {}).get((id(model.root), None, "Layer0"), {})

    layer_hidden = {layer.name: layer.hidden for layer in model.layers}
    # Kept on stats (not just applied to the ViewObject below) so this is
    # checkable headlessly under freecadcmd/CI, where ViewObject doesn't
    # exist at all - not just "assume the GUI path works."
    stats["layer_face_colors"] = {}
    for bucket_key, (shape, colors) in root_buckets.items():
        layer_name, hidden_in_skp = _bucket_layer(bucket_key)
        obj_label = _bucket_label(bucket_key)
        base_name = "".join(c if c.isalnum() else "_" for c in layer_name) or "Layer"
        if hidden_in_skp:
            base_name += "_hidden"
        l_mats, l_tags = root_meta_map.get(bucket_key, ([], []))
        if root_uv_map is not None:
            l_uvs, l_soft = root_uv_map.get(bucket_key, ([], []))
            obj = _create_geometry_object(
                doc,
                f"SketchUpImport_{base_name}",
                obj_label,
                shape,
                colors,
                stats,
                face_uvs=l_uvs,
                soft_midpoints=l_soft,
                face_materials=l_mats,
                face_tags=l_tags,
            )
            stats["layer_face_colors"][obj_label] = colors
            if App.GuiUp and layer_hidden.get(layer_name, False) and not hidden_in_skp:
                obj.ViewObject.Visibility = False
                stats["hidden_layers"] += 1
        else:
            obj = doc.addObject("Part::Feature", f"SketchUpImport_{base_name}")
            obj.Label = obj_label
            obj.Shape = shape
            _set_face_metadata_properties(obj, colors, l_mats, l_tags)
            stats["layer_face_colors"][obj_label] = colors
            if App.GuiUp:
                if len(colors) == shape.countElement("Face"):
                    obj.ViewObject.DiffuseColor = colors
                if layer_hidden.get(layer_name, False) and not hidden_in_skp:
                    obj.ViewObject.Visibility = False
                    stats["hidden_layers"] += 1
        if hidden_in_skp:
            # Its label names the tag plus "(hidden in SketchUp)"; export reads
            # the tag from SketchUpLayer.
            _set_layer_property(obj, layer_name)
            _HierarchyImport._hide(obj)
            obj.addProperty("App::PropertyBool", "SketchUpHidden", "SketchUp",
                            "Hidden in SketchUp itself (Edit > Hide), apart from its tag")
            obj.SketchUpHidden = True
            stats["hidden_in_sketchup"] = stats.get("hidden_in_sketchup", 0) + 1

    if annotations:
        try:
            annots_by_def = _extract_model_annotations(
                model, skp_parsed, filepath=filepath, stats=stats
            )
            defs_with_annots = _build_subtree_has_annots(model, annots_by_def)
            annot_buckets: dict = {}
            counter = [0]
            _collect_world_annotations(
                model.root,
                model,
                annots_by_def,
                None,
                "Layer0",
                annot_buckets,
                frozenset(),
                defs_with_annots,
                counter,
                stats,
            )
            for bucket_key, (t_items, d_items) in annot_buckets.items():
                if not t_items and not d_items:
                    continue
                layer_name, hidden_in_skp = _bucket_layer(bucket_key)
                hide = hidden_in_skp or layer_hidden.get(layer_name, False)
                agrp = None

                def ensure_agrp(layer_name=layer_name, hidden_in_skp=hidden_in_skp, hide=hide):
                    nonlocal agrp
                    if agrp is None:
                        if layer_name == "Layer0":
                            if hidden_in_skp:
                                grp_label = translate("OpenSKP", "Annotations (hidden in SketchUp)")
                            else:
                                grp_label = translate("OpenSKP", "Annotations")
                        else:
                            if hidden_in_skp:
                                grp_label = translate(
                                    "OpenSKP", "Annotations ({tag}) (hidden in SketchUp)"
                                ).format(tag=layer_name)
                            else:
                                grp_label = translate("OpenSKP", "Annotations ({tag})").format(tag=layer_name)
                        agrp = _make_annotations_group(doc, grp_label, layer_name=layer_name)
                        if hide:
                            _hide_annotation_obj(agrp)
                    return agrp

                for txt, wm in t_items:
                    tobj = _create_draft_text_obj(doc, txt, wm, stats, force_hidden=hide, view_axes=_saved_view_axes(model))
                    _attach_annotation_obj(doc, ensure_agrp, tobj, stats, "texts_built")
                for dim, wm in d_items:
                    dobj = _create_draft_dimension_obj(doc, dim, wm, stats, force_hidden=hide)
                    _attach_annotation_obj(doc, ensure_agrp, dobj, stats, "dimensions_built")
        except Exception as exc:
            _record_annotation_failure(stats, exc)

    stats["layers"] = len({_bucket_layer(k)[0] for k in root_buckets})
    return len(shape_cache)

def open(filename):  # noqa: A001 - FreeCAD's own import-module contract
    """Called by FreeCAD when opening a .skp file directly (File > Open).

    Parses ``filename`` before creating the new document and closes the new
    document if building fails, so a damaged or failed import never leaves an
    empty document behind."""
    if _ensure_openskp_for_command() is None:
        return None
    docname = os.path.splitext(os.path.basename(filename))[0]
    return _import_skp_impl(filename, doc=None, create_doc_name=docname)


def insert(filename, docname):
    """Called by FreeCAD when importing a .skp file into an existing
    document (File > Import)."""
    if _ensure_openskp_for_command() is None:
        return None
    try:
        doc = App.getDocument(docname)
    except NameError:
        return _import_skp_impl(filename, doc=None, create_doc_name=docname)
    App.setActiveDocument(doc.Name)
    return import_skp(filename, doc)
