"""Run with FreeCAD's own headless interpreter:

    freecadcmd tests/test_export.py

Round-trips real FreeCAD geometry (a face with a hole, plus a
translated box) through export() and back through openskp's own
Python reader, checking structure (loop counts) and exact coordinates
survive the mm<->inch conversion. Also checks layer (SketchUp "tag")
export: each object's own Label becomes its exported layer.

Material export reads obj.ViewObject.DiffuseColor, which doesn't exist
at all under headless freecadcmd (same limitation materials-import
already has - see check_face_colors() in test_import.py) - so
test_material_export() below exercises the real dedup/registration
logic (_register_face_materials/_material_key/_material_name) against
a lightweight stand-in object carrying a fake ViewObject with real
DiffuseColor data, rather than skipping material export from this
suite entirely. The full path (does the real GUI's own
ViewObject.DiffuseColor actually reach export() this same way) was
verified once directly in a real interactive FreeCAD session - see the
README.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _harness  # noqa: E402  - freecadcmd exits 0 on a failing script; see tests/_harness.py

try:
    import importSKP  # noqa: E402

    import FreeCAD as App  # noqa: E402
    import Part  # noqa: E402
except BaseException:
    _harness.die()


def _make_wire(pts):
    vecs = [App.Vector(*p) for p in pts] + [App.Vector(*pts[0])]
    return Part.makePolygon(vecs)


def run():
    doc = App.newDocument()

    outer = [(0, 0, 0), (100, 0, 0), (100, 100, 0), (0, 100, 0)]
    hole = [(30, 30, 0), (30, 70, 0), (70, 70, 0), (70, 30, 0)]
    face_with_hole = Part.Face([_make_wire(outer), _make_wire(hole)])

    box = Part.makeBox(50, 50, 50)
    box.translate(App.Vector(200, 0, 0))

    obj1 = doc.addObject("Part::Feature", "FaceWithHole")
    obj1.Shape = face_with_hole
    obj2 = doc.addObject("Part::Feature", "Box")
    obj2.Shape = box
    doc.recompute()

    out_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_export_test.skp")
    importSKP.export([obj1, obj2], out_path)

    import openskp  # already registered in sys.modules by importSKP's own import above

    model = openskp.SkpFile.open(out_path).parse()
    os.remove(out_path)

    assert len(model.root.faces) == 7, f"expected 7 faces, got {len(model.root.faces)}"
    loop_counts = sorted(len(f.loops) for f in model.root.faces.values())
    assert loop_counts == [1, 1, 1, 1, 1, 1, 2], loop_counts

    # Layer export: obj1 ("FaceWithHole", 1 face) and obj2 ("Box", 6
    # faces) have different Labels, so must land in 2 distinct Face.layer
    # groups of the right size - not just "some layer got written."
    layer_names = sorted(layer.name for layer in model.layers)
    assert layer_names == ["Box", "FaceWithHole", "Layer0"], layer_names
    by_layer = {}
    for f in model.root.faces.values():
        by_layer.setdefault(f.layer, 0)
        by_layer[f.layer] += 1
    assert len(by_layer) == 2, f"expected 2 distinct Face.layer groups (one per object), got {by_layer}"
    assert sorted(by_layer.values()) == [1, 6], by_layer

    # exact-coordinate check on the hole-bearing face's outer boundary -
    # confirms the mm<->inch round trip is lossless, not just structurally
    # plausible
    hole_face = next(f for f in model.root.faces.values() if len(f.loops) == 2)
    outer_loop = hole_face.loops[0]
    pts_mm = []
    for edge_id, sign in outer_loop:
        edge = model.root.edges[edge_id]
        vid = edge.v1_id if sign >= 0 else edge.v2_id
        v = model.root.vertices[vid]
        pts_mm.append((round(v.x * 25.4, 3), round(v.y * 25.4, 3), round(v.z * 25.4, 3)))
    expected = {(0.0, 0.0, 0.0), (100.0, 0.0, 0.0), (100.0, 100.0, 0.0), (0.0, 100.0, 0.0)}
    assert set(pts_mm) == expected, (pts_mm, expected)

    # The translated box: obj2's shape carries its own placement (x = 200 mm), and
    # its points already include it. Export used to apply the object's placement a
    # second time, which put the box at x = 400 mm.
    box_x = set()
    for f in model.root.faces.values():
        if len(f.loops) != 1:
            continue
        for edge_id, sign in f.loops[0]:
            edge = model.root.edges[edge_id]
            v = model.root.vertices[edge.v1_id if sign >= 0 else edge.v2_id]
            box_x.add(round(v.x * 25.4, 3))
    assert box_x == {200.0, 250.0}, f"the box exported at x = {sorted(box_x)} mm, expected 200 and 250"

    print(
        "export round-trip: OK (7 faces, loop counts", loop_counts,
        ", coordinates exact, layers", layer_names, ")"
    )


class _FakeViewObject:
    def __init__(self, diffuse_color):
        self.DiffuseColor = diffuse_color


class _FakeObjWithColors:
    """A minimal stand-in for a real FreeCAD DocumentObject - export()
    only ever touches .Shape/.ViewObject/.Label/.Placement (and
    hasattr()-checks for .getGlobalPlacement, deliberately absent here
    to exercise that fallback too), so a plain object with just those
    four attributes exercises the exact same code real export() runs
    against a document object, without needing a real GUI session to
    get a real ViewObject from."""

    def __init__(self, shape, diffuse_color, label):
        self.Shape = shape
        self.ViewObject = _FakeViewObject(diffuse_color)
        self.Label = label
        self.Placement = App.Placement()


def test_material_export():
    """Regression test for material export: a Shape's own per-face
    ViewObject.DiffuseColor becomes a SketchUp material, deduplicated
    across faces AND across objects (the same color reused registers
    once). Runs under App.GuiUp forced True with a fake ViewObject
    (see module docstring for why headless freecadcmd needs this)."""
    orig_gui_up = App.GuiUp
    App.GuiUp = True
    try:
        red = (1.0, 0.0, 0.0, 1.0)
        blue_translucent = (0.0, 0.0, 1.0, 0.5)

        box1 = Part.makeBox(10, 10, 10)
        obj1 = _FakeObjWithColors(box1, [red] * len(box1.Faces), "RedBox")

        box2 = Part.makeBox(10, 10, 10)
        box2.translate(App.Vector(50, 0, 0))
        colors2 = [red, red, red, blue_translucent, blue_translucent, blue_translucent]
        assert len(colors2) == len(box2.Faces)
        obj2 = _FakeObjWithColors(box2, colors2, "MixedBox")

        out_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_material_export_test.skp")
        importSKP.export([obj1, obj2], out_path)

        import openskp

        model = openskp.SkpFile.open(out_path).parse()
        os.remove(out_path)

        materials_by_name = {m.name: m for m in model.materials}
        assert len(materials_by_name) == 2, f"expected 2 distinct materials (red reused), got {materials_by_name}"

        red_mats = [m for m in model.materials if m.color[:3] == (255, 0, 0)]
        assert len(red_mats) == 1, red_mats
        assert red_mats[0].transparency == 1.0, red_mats[0].transparency

        blue_mats = [m for m in model.materials if m.color[:3] == (0, 0, 255)]
        assert len(blue_mats) == 1, blue_mats
        assert abs(blue_mats[0].transparency - 0.5) < 1e-3, blue_mats[0].transparency

        by_material = {}
        for f in model.root.faces.values():
            by_material.setdefault(f.material_id, 0)
            by_material[f.material_id] += 1
        assert len(by_material) == 2, f"expected 2 distinct Face.material_id groups, got {by_material}"
        assert sorted(by_material.values()) == [3, 9], (
            f"expected 9 red faces (6 from RedBox + 3 from MixedBox) and 3 blue, got {by_material}"
        )

        print("test_material_export: OK (2 distinct materials, red reused across objects, correctly split)")
    finally:
        App.GuiUp = orig_gui_up


def test_component_and_flat_mixed_export():
    """App::Link instances export as SketchUp components/instances while plain
    Part::Features stay loose root faces in the same file (#28)."""
    doc = App.newDocument()
    out_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_mixed_export_test.skp")
    try:
        part = doc.addObject("App::Part", "Post")
        part.Label = "Post"
        post_feat = doc.addObject("Part::Feature", "PostGeom")
        post_feat.Shape = Part.makeBox(25.4, 50.8, 254.0)
        part.addObject(post_feat)
        part.Visibility = False

        link_a = doc.addObject("App::Link", "LinkA")
        link_a.Label = "Post A"
        link_a.LinkedObject = part
        link_a.addProperty("App::PropertyString", "SketchUpLayer", "SketchUp", "")
        link_a.SketchUpLayer = "Posts"

        link_b = doc.addObject("App::Link", "LinkB")
        link_b.Label = "Post B"
        link_b.LinkedObject = part
        link_b.Placement = App.Placement(App.Vector(508.0, 0.0, 0.0), App.Rotation())
        link_b.ScaleVector = App.Vector(-1.0, 2.0, 1.0)
        link_b.addProperty("App::PropertyString", "SketchUpLayer", "SketchUp", "")
        link_b.SketchUpLayer = "Posts"

        slab = doc.addObject("Part::Feature", "Slab")
        slab.Label = "Slabs"
        slab.Shape = Part.makeBox(100.0, 100.0, 10.0)
        doc.recompute()

        importSKP.export([link_a, link_b, slab], out_path)
        stats = importSKP.last_export_stats
        assert stats["definitions_written"] == 1 and stats["instances_written"] == 2, stats

        import openskp

        model = openskp.SkpFile.open(out_path).parse()
        defs = [d for d in model.definitions.values() if d is not model.root]
        assert len(defs) == 1 and defs[0].name == "Post" and len(defs[0].faces) == 6
        assert len(model.root.faces) == 6, len(model.root.faces)
        insts = {i.name: i for i in model.root.instances}
        assert sorted(insts) == ["Post A", "Post B"]
        assert insts["Post A"].layer == "Posts" and insts["Post B"].layer == "Posts"
        assert tuple(round(v, 5) for v in insts["Post B"].matrix[:12]) == (
            -1.0, 0.0, 0.0,
            0.0, 2.0, 0.0,
            0.0, 0.0, 1.0,
            20.0, 0.0, 0.0,
        ), insts["Post B"].matrix
        assert sorted(layer.name for layer in model.layers) == ["Layer0", "Posts", "Slabs"]
        print("test_component_and_flat_mixed_export: OK (1 Post definition, 2 instances incl. mirror+scale, 6 loose Slab faces)")
    finally:
        App.closeDocument(doc.Name)
        if os.path.exists(out_path):
            os.remove(out_path)


def _exported_area_mm2(model):
    """Total area of the root faces of ``model``, in square millimetres."""
    total = 0.0
    for f in model.root.faces.values():
        ids = []
        for edge_id, sign in f.loops[0]:
            edge = model.root.edges[edge_id]
            ids.append(edge.v1_id if sign >= 0 else edge.v2_id)
        p = [model.root.vertices[i] for i in ids]
        cx = cy = cz = 0.0
        for k in range(1, len(p) - 1):
            ux, uy, uz = p[k].x - p[0].x, p[k].y - p[0].y, p[k].z - p[0].z
            vx, vy, vz = p[k + 1].x - p[0].x, p[k + 1].y - p[0].y, p[k + 1].z - p[0].z
            cx += uy * vz - uz * vy
            cy += uz * vx - ux * vz
            cz += ux * vy - uy * vx
        outer = 0.5 * (cx * cx + cy * cy + cz * cz) ** 0.5
        total += outer * 25.4 * 25.4
    return total


def test_curved_faces_of_any_kind_export():
    """Only cylinders, cones, spheres and tori used to be split into triangles;
    any other curved face (a loft, a sweep, the side of a Pad from a spline
    sketch) was left out of the file, as was a flat face a hair off its plane.
    Every one of them must reach the file, with its area."""
    doc = App.newDocument()
    out_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_curved_export_test.skp")
    try:
        # The side of a Pad from a closed spline sketch: a surface of extrusion.
        spline = Part.BSplineCurve()
        spline.interpolate(
            [App.Vector(0, 0, 0), App.Vector(40, -10, 0), App.Vector(70, 20, 0),
             App.Vector(40, 50, 0), App.Vector(5, 35, 0)],
            PeriodicFlag=True,
        )
        padded = Part.Face(Part.Wire(spline.toShape())).extrude(App.Vector(0, 0, 30))
        # A loft between two circles that don't share an axis: B-spline sides.
        low = Part.Wire(Part.makeCircle(20, App.Vector(200, 0, 0)))
        high = Part.Wire(Part.makeCircle(10, App.Vector(215, 5, 50)))
        loft = Part.makeLoft([low, high], True)
        # A filled face over a quad a hair off flat (0.01 mm on a 100 mm face).
        warped = Part.makeFilledFace(Part.makePolygon([
            App.Vector(400, 0, 0), App.Vector(500, 0, 0), App.Vector(500, 100, 0.01),
            App.Vector(400, 100, 0), App.Vector(400, 0, 0),
        ]).Edges)

        kinds = sorted({type(f.Surface).__name__ for s in (padded, loft, warped) for f in s.Faces})
        assert any(k not in ("Plane", "Cylinder", "Cone", "Sphere", "Toroid") for k in kinds), kinds

        objs = []
        for name, shape in (("Padded", padded), ("Loft", loft), ("Warped", warped)):
            obj = doc.addObject("Part::Feature", name)
            obj.Shape = shape
            objs.append(obj)
        doc.recompute()

        importSKP.export(objs, out_path)
        stats = importSKP.last_export_stats
        assert stats["faces_skipped"] == 0, stats
        assert stats.get("faces_tessellated", 0) >= 3, stats

        import openskp

        model = openskp.SkpFile.open(out_path).parse()
        want = sum(o.Shape.Area for o in objs)
        got = _exported_area_mm2(model)
        assert abs(got - want) < 0.03 * want, (got, want, kinds)
        print(
            f"test_curved_faces_of_any_kind_export: OK ({kinds}, area {got:.0f} of {want:.0f} mm2, "
            f"{stats['faces_tessellated']} faces split into triangles)"
        )
    finally:
        App.closeDocument(doc.Name)
        if os.path.exists(out_path):
            os.remove(out_path)


def _parse_face_signature(skp_path):
    """Returns ``(used_mat_names, textured_mat_names, layer_names, def_face_triples, root_inst_count)``
    where ``def_face_triples`` maps ``def_name -> sorted Counter-like dict of
    (front_material_name, face_tag_name) -> face_count``."""
    import openskp

    skp = openskp.SkpFile.open(skp_path)
    model = skp.parse()
    lmap = (getattr(skp, "_parsed", None) or {}).get("layer_id_to_name") or {}
    mat_names = {m.id: m.name for m in model.materials}

    def _ftag(face):
        explicit = getattr(face, "layer_name", None)
        if isinstance(explicit, str):
            return explicit or "Layer0"
        if face.layer in (None, 0, ""):
            return "Layer0"
        return lmap.get(face.layer, "Layer0")

    def_triples = {}
    used_mats = set()
    for d in model.definitions.values():
        if d is model.root:
            continue
        counts = {}
        for f in d.faces.values():
            mn = mat_names.get(f.material_id, "")
            if mn:
                used_mats.add(mn)
            key = (mn, _ftag(f))
            counts[key] = counts.get(key, 0) + 1
        def_triples[d.name] = counts

    all_mat_names = sorted(m.name for m in model.materials)
    tex_mat_names = sorted(m.name for m in model.materials if m.texture is not None and m.texture.data)
    layer_names = sorted(layer.name for layer in model.layers)
    return all_mat_names, sorted(used_mats), tex_mat_names, layer_names, def_triples, len(model.root.instances)


def test_garden_studio_round_trip_material_names_and_face_tags():
    """Round-trips ``docs/samples/garden_studio.skp`` (#55):
    1. Direct import (with textures) -> export preserves every used SketchUp
       material name (all 18; the 19th material, Foliage 3, is unused in the
       sample file), all 4 textured images, all 13 components / 270 faces,
       and every face's own SketchUp tag (including the 20 Glazing faces
       inside Garden studio).
    2. Saving the FreeCAD document as .FCStd, closing it, reopening it, and
       exporting produces the exact same material names and face tags.
    3. Recolouring a face in FreeCAD (plain Part::Feature and textured
       Part::FeaturePython, plus single-colour whole-object edits) gives that
       face a ``Color_RRGGBB`` material while unchanged faces keep their
       SketchUp material names and tags.
    4. Plain import (textures=False) also keeps all 18 used material names and
       all face tags through export and .FCStd reopen.
    """
    import tempfile

    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    sample_path = os.path.join(repo_root, "docs", "samples", "garden_studio.skp")
    assert os.path.isfile(sample_path), f"missing sample model: {sample_path}"

    orig_all_mats, orig_used_mats, orig_tex_mats, _orig_layers, orig_defs, orig_root_insts = _parse_face_signature(
        sample_path
    )
    assert len(orig_all_mats) == 19 and len(orig_used_mats) == 18, (orig_all_mats, orig_used_mats)
    assert sorted(set(orig_all_mats) - set(orig_used_mats)) == ["Foliage 3"]
    assert orig_tex_mats == ["Cedar cladding", "Deck boards", "Lawn", "Stone"], orig_tex_mats
    assert orig_defs["Garden studio"][("Anthracite frame", "Glazing")] == 16
    assert orig_defs["Garden studio"][("Glass", "Glazing")] == 4

    with tempfile.TemporaryDirectory() as tmp:
        # 1. Direct round trip (textures=True)
        doc = App.newDocument("GardenStudioRT")
        try:
            importSKP.import_skp(sample_path, doc, merge=False, textures=True)
            # Plain untextured objects must stay Part::Feature with face metadata properties
            by_label = {o.Label: o for o in doc.Objects}
            roof_geom = by_label["Roof geometry"]
            cabin_geom = by_label["Garden studio geometry"]
            assert roof_geom.TypeId == "Part::Feature", roof_geom.TypeId
            assert cabin_geom.TypeId == "Part::FeaturePython", cabin_geom.TypeId
            assert set(roof_geom.SketchUpFaceMaterials) == {"Roof metal", "Fascia"}
            assert list(roof_geom.SketchUpFaceTags) == ["Roof"] * 6
            assert list(cabin_geom.SketchUpFaceTags).count("Glazing") == 20
            assert list(cabin_geom.SketchUpFaceTags).count("Cabin") == 25

            rt_direct = os.path.join(tmp, "garden_studio_direct.skp")
            importSKP.export(list(doc.Objects), rt_direct)

            all_m, used_m, tex_m, rt_layers, rt_defs, rt_insts = _parse_face_signature(rt_direct)
            assert all_m == orig_used_mats, (all_m, orig_used_mats)
            assert used_m == orig_used_mats, (used_m, orig_used_mats)
            assert not any(n.startswith("Color_") for n in all_m), all_m
            assert tex_m == orig_tex_mats, (tex_m, orig_tex_mats)
            assert "Glazing" in rt_layers, rt_layers
            assert rt_insts == orig_root_insts, (rt_insts, orig_root_insts)
            assert rt_defs == orig_defs, (rt_defs, orig_defs)

            # 2. Save .FCStd -> close -> reopen -> export
            fcstd_path = os.path.join(tmp, "garden_studio.FCStd")
            doc.saveAs(fcstd_path)
        finally:
            App.closeDocument(doc.Name)

        reopened = App.openDocument(fcstd_path)
        try:
            rt_reopen = os.path.join(tmp, "garden_studio_reopened.skp")
            importSKP.export(list(reopened.Objects), rt_reopen)
            all_r, used_r, tex_r, layers_r, defs_r, insts_r = _parse_face_signature(rt_reopen)
            assert all_r == orig_used_mats, (all_r, orig_used_mats)
            assert used_r == orig_used_mats, (used_r, orig_used_mats)
            assert tex_r == orig_tex_mats, (tex_r, orig_tex_mats)
            assert "Glazing" in layers_r, layers_r
            assert insts_r == orig_root_insts, (insts_r, orig_root_insts)
            assert defs_r == orig_defs, (defs_r, orig_defs)

            # 3. Recolouring a face in FreeCAD -> Color_RRGGBB (plain & textured objects)
            re_by_label = {o.Label: o for o in reopened.Objects}
            re_roof = re_by_label["Roof geometry"]
            re_cabin = re_by_label["Garden studio geometry"]

            class _RecoloredProxy:
                """Wraps a real FreeCAD object as a standalone root object to
                simulate a GUI ViewObject.DiffuseColor edit headlessly."""

                def __init__(self, wrapped, diffuse_color):
                    self._w = wrapped
                    self.ViewObject = _FakeViewObject(diffuse_color)
                    self.InList = []

                def getParentGroup(self):
                    return None

                def getParentGeoFeatureGroup(self):
                    return None

                def __getattr__(self, name):
                    return getattr(self._w, name)

            orig_gui = App.GuiUp
            App.GuiUp = True
            try:
                # Recolour the Roof metal face of Roof -> bright red, leave Fascia faces unchanged
                roof_metal_idx = list(re_roof.SketchUpFaceMaterials).index("Roof metal")
                roof_cols = [
                    tuple(int(p) / (100.0 if k == 3 else 255.0) for k, p in enumerate(s.split(",")))
                    for s in re_roof.SketchUpFaceColors
                ]
                roof_edited = list(roof_cols)
                roof_edited[roof_metal_idx] = (1.0, 0.0, 0.0, 1.0)
                roof_wrap = _RecoloredProxy(re_roof, roof_edited)

                out_recolor_plain = os.path.join(tmp, "roof_recolored.skp")
                importSKP.export([roof_wrap], out_recolor_plain)
                import openskp

                skp_rp = openskp.SkpFile.open(out_recolor_plain)
                m_rp = skp_rp.parse()
                rp_lmap = skp_rp._parsed.get("layer_id_to_name", {})
                rp_names = sorted(m.name for m in m_rp.materials)
                assert "Color_FF0000" in rp_names, rp_names
                assert "Fascia" in rp_names, rp_names
                # The sole Roof metal face was recoloured, so Roof metal is replaced by Color_FF0000
                assert "Roof metal" not in rp_names, rp_names
                assert {rp_lmap.get(f.layer) for f in m_rp.root.faces.values()} == {"Roof"}

                # Whole-object single-colour edit (len(DiffuseColor) == 1) on Chair -> Color_00FF00
                re_chair = re_by_label["Chair geometry"]
                chair_wrap = _RecoloredProxy(re_chair, [(0.0, 1.0, 0.0, 1.0)])
                out_chair_recolor = os.path.join(tmp, "chair_recolored.skp")
                importSKP.export([chair_wrap], out_chair_recolor)
                m_ch = openskp.SkpFile.open(out_chair_recolor).parse()
                assert [m.name for m in m_ch.materials] == ["Color_00FF00"], [m.name for m in m_ch.materials]

                # Recolour the Oak floor face of textured Garden studio -> Color_00FFFF while keeping Glazing tag
                import json

                uv_recs = json.loads(re_cabin.SketchUpFaceUVsJSON)["faces"]
                mats_d, _ = importSKP._resolve_object_materials_and_blobs(re_cabin)
                doc_uid = importSKP._doc_uid(reopened)
                cabin_dc = [
                    importSKP._initial_side_diffuse_rgba(rec[0], mats_d, doc_uid=doc_uid)
                    for rec in uv_recs
                ]
                oak_idx = list(re_cabin.SketchUpFaceMaterials).index("Oak floor")
                cabin_dc[oak_idx] = (0.0, 1.0, 1.0, 1.0)
                cabin_wrap = _RecoloredProxy(re_cabin, cabin_dc)
                out_cabin_recolor = os.path.join(tmp, "cabin_recolored.skp")
                importSKP.export([cabin_wrap], out_cabin_recolor)
                skp_cb = openskp.SkpFile.open(out_cabin_recolor)
                m_cb = skp_cb.parse()
                cb_lmap = skp_cb._parsed.get("layer_id_to_name", {})
                cb_names = sorted(m.name for m in m_cb.materials)
                assert "Color_00FFFF" in cb_names and "Oak floor" not in cb_names, cb_names
                assert "Glass" in cb_names and "Anthracite frame" in cb_names, cb_names
                assert sum(1 for f in m_cb.root.faces.values() if cb_lmap.get(f.layer) == "Glazing") == 20
            finally:
                App.GuiUp = orig_gui
        finally:
            App.closeDocument(reopened.Name)

        # 4. Plain import (textures=False) keeps all 18 used material names & face tags too
        doc_plain = App.newDocument("GardenStudioPlain")
        try:
            importSKP.import_skp(sample_path, doc_plain, merge=False, textures=False)
            assert all(o.TypeId != "Part::FeaturePython" for o in doc_plain.Objects)
            rt_plain = os.path.join(tmp, "garden_studio_plain.skp")
            importSKP.export(list(doc_plain.Objects), rt_plain)
            all_p, used_p, tex_p, layers_p, defs_p, insts_p = _parse_face_signature(rt_plain)
            assert all_p == orig_used_mats, (all_p, orig_used_mats)
            assert used_p == orig_used_mats, (used_p, orig_used_mats)
            assert tex_p == [], tex_p
            assert "Glazing" in layers_p, layers_p
            assert insts_p == orig_root_insts, (insts_p, orig_root_insts)
            assert defs_p == orig_defs, (defs_p, orig_defs)
        finally:
            App.closeDocument(doc_plain.Name)

    print(
        "test_garden_studio_round_trip_material_names_and_face_tags: OK "
        "(18/18 used material names, 4 textures, 20 Glazing faces across direct, .FCStd reopen, "
        "plain import, and Color_RRGGBB on recoloured faces)"
    )


def test_face_metadata_solids_merged_and_stale_shape():
    """Verifies per-face material names and face tags survive MakeSolids sewing
    (where faces are reordered), merged-layout import, and gracefully fall back
    if an imported shape's face count changes after an edit (#55)."""
    import tempfile
    import openskp

    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "solid_tags_src.skp")
        b = openskp.create()
        m_wall = b.add_material("BrickWall", (180, 70, 50))
        m_glass = b.add_material("WindowGlass", (160, 210, 235), opacity=0.4)
        ly_shell = b.add_layer("Shell")
        ly_glaz = b.add_layer("Glazing")
        with b.add_component_definition("UnitBox") as box_def:
            # Closed 10x10x10 cube: 5 BrickWall/Shell faces + 1 WindowGlass/Glazing top face
            s = 10.0
            p000, p100, p110, p010 = (0, 0, 0), (s, 0, 0), (s, s, 0), (0, s, 0)
            p001, p101, p111, p011 = (0, 0, s), (s, 0, s), (s, s, s), (0, s, s)
            box_def.add_face([p000, p010, p110, p100], material=m_wall, layer=ly_shell)
            box_def.add_face([p000, p100, p101, p001], material=m_wall, layer=ly_shell)
            box_def.add_face([p100, p110, p111, p101], material=m_wall, layer=ly_shell)
            box_def.add_face([p110, p010, p011, p111], material=m_wall, layer=ly_shell)
            box_def.add_face([p010, p000, p001, p011], material=m_wall, layer=ly_shell)
            box_def.add_face([p001, p101, p111, p011], material=m_glass, layer=ly_glaz)
        b.add_instance(box_def, name="Unit 1", translation=(0, 0, 0), layer=ly_shell)
        with open(src, "wb") as fh:
            fh.write(b.to_bytes())

        # 1. solids=True (sewShape rebuilds faces in shell order)
        doc_s = App.newDocument("SolidFaceMeta")
        try:
            importSKP.import_skp(src, doc_s, merge=False, solids=True)
            assert importSKP.last_import_stats["solids_built"] == 1
            out_s = os.path.join(tmp, "solid_rt.skp")
            importSKP.export(list(doc_s.Objects), out_s)
            all_s, used_s, _, layers_s, defs_s, _ = _parse_face_signature(out_s)
            assert all_s == ["BrickWall", "WindowGlass"], all_s
            assert "Glazing" in layers_s, layers_s
            assert defs_s["UnitBox"] == {
                ("BrickWall", "Shell"): 5,
                ("WindowGlass", "Glazing"): 1,
            }, defs_s["UnitBox"]
        finally:
            App.closeDocument(doc_s.Name)

        # 2. merge=True keeps face-level Glazing tag and both material names
        doc_m = App.newDocument("MergedFaceMeta")
        try:
            importSKP.import_skp(src, doc_m, merge=True)
            out_m = os.path.join(tmp, "merged_rt.skp")
            importSKP.export(list(doc_m.Objects), out_m)
            skp_m = openskp.SkpFile.open(out_m)
            mod_m = skp_m.parse()
            lmap_m = skp_m._parsed.get("layer_id_to_name", {})
            mnames_m = {m.id: m.name for m in mod_m.materials}
            pairs_m = {}
            for f in mod_m.root.faces.values():
                k = (mnames_m.get(f.material_id, ""), lmap_m.get(f.layer, "Layer0"))
                pairs_m[k] = pairs_m.get(k, 0) + 1
            assert pairs_m == {("BrickWall", "Shell"): 5, ("WindowGlass", "Glazing"): 1}, pairs_m
        finally:
            App.closeDocument(doc_m.Name)

        # 3. Stale shape edit (different face count) cleanly ignores mismatched lists
        doc_e = App.newDocument("StaleShapeMeta")
        try:
            importSKP.import_skp(src, doc_e, merge=True)
            obj = next(o for o in doc_e.Objects if hasattr(o, "SketchUpFaceMaterials"))
            # Replace 6-face box with a 1-face quad so face count disagrees
            obj.Shape = Part.Face(_make_wire([(0, 0, 0), (50, 0, 0), (50, 50, 0), (0, 50, 0)]))
            out_e = os.path.join(tmp, "stale_rt.skp")
            importSKP.export([obj], out_e)
            mod_e = openskp.SkpFile.open(out_e).parse()
            assert len(mod_e.root.faces) == 1 and len(mod_e.materials) == 0
        finally:
            App.closeDocument(doc_e.Name)

    print("test_face_metadata_solids_merged_and_stale_shape: OK (solids sewing, merged layout, stale shape fallback)")


def _main():
    run()
    test_material_export()
    test_component_and_flat_mixed_export()
    test_curved_faces_of_any_kind_export()
    test_garden_studio_round_trip_material_names_and_face_tags()
    test_face_metadata_solids_merged_and_stale_shape()


# Note: freecadcmd runs a script file as a module named after the file,
# not "__main__" - see tests/test_import.py's own note on this. It also exits 0
# when the script raises, so a failure has to end the process itself.
_harness.run(_main)
