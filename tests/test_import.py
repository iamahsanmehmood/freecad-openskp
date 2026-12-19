"""Run with FreeCAD's own headless interpreter, e.g.:

    freecadcmd tests/test_import.py

Verifies importer.import_skp() in its merged layout (merge=True: one object per
SketchUp tag; the component hierarchy is tests/test_hierarchy.py) against real
fixture files, checking
face count, validity, absence of degenerate (zero-area/NaN) faces, AND
loose-edge (structural-framing/light-gauge-steel) run count - not just
"it didn't crash." The loose-edge count is the regression guard for a
real gap: a definition made entirely of loose edges contributed nothing
to the import at all before openskp.loose_edge_runs() existed - found
testing against a real structural-framing file (1,077 runs across 93 of
145 definitions, all silently missing beforehand), the same class of bug
already found and fixed in the Blender addon.
"""
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _harness  # noqa: E402  - freecadcmd exits 0 on a failing script; see tests/_harness.py
_harness.enable_repo_package()

try:
    from freecad.openskp_importer import importer  # noqa: E402

    import FreeCAD as App  # noqa: E402
except BaseException:
    _harness.die()

FIXTURES_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "fixtures"
)

# Expected (faces, invalid, nan_area, loose_edges, layers, hidden_layers) per
# fixture - from the README's own "Verification status" table. A real
# regression (a suddenly-degenerate import, loose edges silently dropping
# again, or layers no longer splitting into separate objects) must fail this
# test, not just print a different number - that's the whole point of
# pinning these rather than only checking "didn't crash." Both fixtures only
# use SketchUp's default "Layer0" (unhidden) - real multi-layer/hidden-layer
# splitting was verified separately against a real external structural-
# framing file (see importer.py's module docstring and the README).
EXPECTED = {
    "SU_File.skp": (32, 0, 0, 0, 1, 0),
    # One of its 20 loose edges is hidden in SketchUp, so it is in a second object.
    "capilla_quiroz_v17.skp": (192, 0, 0, 20, 2, 0),
    # a loose arc (one real arc edge, not a polyline), a disc and a half disc (two faces); see
    # check_arcs. The same model saved as SketchUp 2017 (classic container) and 2021 (VFF).
    "arcs_2017.skp": (2, 0, 0, 1, 1, 0),
    "arcs_2021.skp": (2, 0, 0, 1, 1, 0),
    "Test_Component.skp": (124, 0, 0, 0, 1, 0),
    # one 100 in cube placed twice, once scaled through the 3x3 and once through the matrix's
    # scale term (openskp#444); see check_scale_term. Saved by SketchUp's own library as 2021 and 6.
    "instance_scale_term_2021.skp": (12, 0, 0, 0, 1, 0),
    "instance_scale_term_v6.skp": (12, 0, 0, 0, 1, 0),
    # a 20 x 20 x 2 in rectangular plate with an r = 4 in circular through-hole (30 faces: top and
    # bottom perforated faces, 4 outer sides, 24 smoothed inner bore facets), saved via SketchUp's
    # own library as 2017 and 2021; see tests/test_curved_surfaces.py.
    "plate_with_hole_2017.skp": (30, 0, 0, 0, 1, 0),
    "plate_with_hole_2021.skp": (30, 0, 0, 0, 1, 0),
    # curved-surface fixtures (#18) built and saved via SketchUp's own C library as 2017 and 2021:
    # cylinder (r=5, h=12), frustum (r1=6, r2=3, h=4), and an asymmetric smoothed blob (168 triangles).
    "cylinder_2017.skp": (26, 0, 0, 0, 1, 0),
    "cylinder_2021.skp": (26, 0, 0, 0, 1, 0),
    "frustum_2017.skp": (26, 0, 0, 0, 1, 0),
    "frustum_2021.skp": (26, 0, 0, 0, 1, 0),
    "smoothed_blob_2017.skp": (168, 0, 0, 0, 1, 0),
    "smoothed_blob_2021.skp": (168, 0, 0, 0, 1, 0),
    "sphere_2017.skp": (128, 0, 0, 0, 1, 0),
    "sphere_2021.skp": (128, 0, 0, 0, 1, 0),
    # SDK-written annotations fixtures (#29, saved as 2017 and 2021): 1 root slab on Layer0 +
    # 1 Beam component on Framing, carrying a leader text, a screen text, and two linear dimensions.
    "annotations_2017.skp": (2, 0, 0, 0, 2, 0),
    "annotations_2021.skp": (2, 0, 0, 0, 2, 0),
    # SketchUp 2018 text labels (openskp 1.8.0 leader vectors): one face in "Inner", placed
    # through "Outer", one loose edge at the root, and four texts.
    "text_labels_2018.skp": (1, 0, 0, 1, 1, 0),
    # Content hidden in SketchUp (Edit > Hide): 6 shown faces on "Layer0" and 7 hidden ones in a
    # second, hidden object "Layer0 (hidden in SketchUp)", so two objects for one tag.
    "hidden_in_sketchup_2021.skp": (13, 0, 0, 0, 2, 0),
    # Textured-material fixtures (#30): existing openskp fixtures (colorize material palette + BMP/GIF/TGA/TIFF
    # 2021 single-quad fixtures) plus SDK-written 2017 & 2021 UV/projection/inheritance/cutout fixtures.
    "legacy_textured_colorize_2017.skp": (0, 0, 0, 0, 0, 0),
    "texture_bmp_2021.skp": (1, 0, 0, 0, 1, 0),
    "texture_gif_2021.skp": (1, 0, 0, 0, 1, 0),
    "texture_tga_2021.skp": (1, 0, 0, 0, 1, 0),
    "texture_tiff_2021.skp": (1, 0, 0, 0, 1, 0),
    "textures_uv_2017.skp": (6, 0, 0, 0, 1, 0),
    "textures_uv_2021.skp": (6, 0, 0, 0, 1, 0),
    "textures_mirrored_2017.skp": (4, 0, 0, 0, 1, 0),
}


def _expected_warnings(fixture_name):
    if fixture_name == "annotations_2017.skp":
        return ["annotations_2017.skp: skipped 1 text(s) without a 3D position"]
    if fixture_name == "annotations_2021.skp":
        return ["annotations_2021.skp: skipped 1 text(s) without a 3D position"]
    if fixture_name == "capilla_quiroz_v17.skp":
        out = []
        unres = importer.last_import_stats.get("dimensions_skipped_unresolved", 0)
        if unres:
            out.append(f"capilla_quiroz_v17.skp: skipped {unres} dimension(s) with unresolved endpoints")
        if importer.last_import_stats.get("texts_skipped_no_position"):
            out.append("capilla_quiroz_v17.skp: skipped 1 text(s) without a 3D position")
        return out
    return []


def check(fixture_name):
    path = os.path.join(FIXTURES_DIR, fixture_name)
    expected = EXPECTED.get(fixture_name)
    doc = App.newDocument()
    try:
        importer.import_skp(path, doc, merge=True)
        objs = [o for o in doc.Objects if hasattr(o, "Shape")]
        if expected is None or expected[0] > 0 or expected[3] > 0:
            assert objs, f"{fixture_name}: no shape object created"

        # One object per layer now (not always exactly one object overall)
        # - aggregate faces/edges across all of them, matching how the
        # rest of this test already treats "the import" as a whole rather
        # than any single object.
        faces = [f for o in objs for f in o.Shape.Faces]
        invalid = [f for f in faces if not f.isValid()]
        nan_area = [f for f in faces if math.isnan(f.Area)]

        face_edge_hashes = {e.hashCode() for f in faces for e in f.Edges}
        loose_edges = [e for o in objs for e in o.Shape.Edges if e.hashCode() not in face_edge_hashes]

        layer_count, hidden_count = check_layers(fixture_name, objs)
        got = (len(faces), len(invalid), len(nan_area), len(loose_edges), layer_count, hidden_count)
        print(
            f"{fixture_name}: {got[0]} faces, {got[1]} invalid, {got[2]} NaN-area, "
            f"{got[3]} loose edges, {got[4]} layers ({got[5]} hidden)"
        )
        expected = EXPECTED.get(fixture_name)
        if expected is not None:
            assert got == expected, (
                f"{fixture_name}: expected {expected} "
                f"(faces, invalid, nan_area, loose_edges, layers, hidden_layers), got {got}"
            )
        assert importer.last_import_stats["unread_root_entities"] == 0, fixture_name
        want_warnings = _expected_warnings(fixture_name)
        assert importer.last_import_stats["warnings"] == want_warnings, (
            fixture_name, importer.last_import_stats["warnings"], want_warnings
        )
        check_face_colors(fixture_name, len(faces))
        return got
    finally:
        App.closeDocument(doc.Name)


def check_layers(fixture_name, objs):
    """Returns (layer_count, hidden_count) and checks the mechanics: each
    object's Label is a real layer name (not FreeCAD's own sanitized/
    de-duplicated internal Name), every Label is distinct (one object per
    layer, not several accidentally sharing one), and - only under the
    real GUI, since ViewObject doesn't exist under headless freecadcmd -
    that a layer's own hidden flag (model.layers' Layer.hidden) landed on
    the right object's ViewObject.Visibility."""
    labels = [o.Label for o in objs]
    assert len(set(labels)) == len(labels), f"{fixture_name}: duplicate layer Labels {labels}"

    hidden_count = 0
    if App.GuiUp:
        for o in objs:
            if not o.ViewObject.Visibility:
                hidden_count += 1
    return (len(objs), hidden_count)


# Per fixture: expected distinct RGBA colors present after material
# resolution (rounded to 3dp) - pinned from real, independently-verified
# facts about these exact source files: SU_File.skp carries no materials
# at all (every face falls back to the shared default), while
# capilla_quiroz_v17.skp's 0.5/0.7-alpha translucent glass materials were
# already cross-validated once, independently, against openskp's own
# build_instanced_scene() output while adding the equivalent Blender
# materials support (see blender-openskp/tests/test_import.py) - the SAME
# source file, so those two alpha values recurring here is a genuine
# cross-check, not a coincidence.
EXPECTED_DISTINCT_ALPHAS = {
    "SU_File.skp": {1.0},
    "capilla_quiroz_v17.skp": {0.5, 0.7, 1.0},
}


def check_face_colors(fixture_name, expected_face_count):
    """Cross-checks material -> per-face-color resolution directly
    (import_skp() itself only applies ViewObject.DiffuseColor when
    App.GuiUp, which freecadcmd never is - so this calls the same
    _get_local_shape() used in production directly, the only way to
    exercise this headlessly) against the pinned facts above, not just
    "some color got produced." Aggregates across every layer bucket
    _get_local_shape() returns, same reasoning as check()'s own
    aggregation across doc.Objects."""
    import openskp

    path = os.path.join(FIXTURES_DIR, fixture_name)
    model = openskp.SkpFile.open(path).parse()

    stats = {"faces_built": 0, "faces_skipped": 0, "placements": 0, "edge_runs_built": 0, "edge_runs_skipped": 0, "arcs_built": 0}
    root_buckets = importer._get_local_shape(model.root, model, stats, {}, frozenset())
    if expected_face_count == 0 and not root_buckets:
        print(f"{fixture_name}: 0 faces (material-only fixture) - OK")
        return
    assert root_buckets, f"{fixture_name}: _get_local_shape produced no layer buckets at all"

    all_colors = []
    total_faces = 0
    for layer_name, (shape, colors) in root_buckets.items():
        assert len(colors) == len(shape.Faces), (
            f"{fixture_name}/{layer_name}: {len(colors)} face colors for {len(shape.Faces)} faces - "
            "must be 1:1 with Shape.Faces, since ViewObject.DiffuseColor is applied positionally"
        )
        all_colors.extend(colors)
        total_faces += len(shape.Faces)

    assert total_faces == expected_face_count, (
        f"{fixture_name}: {total_faces} faces across {len(root_buckets)} layer(s), expected {expected_face_count}"
    )

    got_alphas = {round(c[3], 3) for c in all_colors}
    expected_alphas = EXPECTED_DISTINCT_ALPHAS.get(fixture_name)
    if expected_alphas is not None:
        assert got_alphas == expected_alphas, (
            f"{fixture_name}: expected alpha values {expected_alphas}, got {got_alphas}"
        )
    print(
        f"{fixture_name}: {len(set(all_colors))} distinct face colors across {len(root_buckets)} "
        f"layer(s), alphas {sorted(got_alphas)} - OK"
    )


def check_nonuniform_scale():
    """Regression test for a real bug: Shape.transformShape() without
    checkScale=True silently falls back to OCCT's similarity-only
    gp_Trsf transform, which can't represent non-uniform scale and
    collapses it to the geometric mean of the three axes instead -
    confirmed directly (a 2x/3x/0.5x placement came out a flat ~1.44x on
    every axis before this was fixed). Builds a synthetic file with a
    component placed three ways (identity, non-uniform scale, that same
    scale combined with a 90deg rotation - to also catch a transform-
    ORDER bug scale alone could hide) via openskp's own writer, so the
    expected bounding boxes are computed directly from the matrices this
    test itself authored, independent of every code path being tested."""
    import openskp

    builder = openskp.create()
    with builder.add_component_definition("CornerBox") as cb:
        cb.add_face([(0, 0, 0), (10, 0, 0), (10, 10, 0), (0, 10, 0)])
        cb.add_face([(0, 0, 0), (10, 0, 0), (10, 0, 10), (0, 0, 10)])
        cb.add_face([(0, 0, 0), (0, 10, 0), (0, 10, 10), (0, 0, 10)])

    IDENTITY = (1, 0, 0, 0, 1, 0, 0, 0, 1)
    SCALE = (2, 0, 0, 0, 3, 0, 0, 0, 0.5)
    ROT_Z = (0, -1, 0, 1, 0, 0, 0, 0, 1)  # 90deg about Z

    def matmul3(a, b):
        return tuple(
            sum(a[r * 3 + k] * b[k * 3 + col] for k in range(3))
            for r in range(3) for col in range(3)
        )

    SCALE_THEN_ROTATE = matmul3(ROT_Z, SCALE)

    builder.add_instance(cb, name="Identity", matrix3x3=IDENTITY, translation=(0, 0, 0))
    builder.add_instance(cb, name="Scaled", matrix3x3=SCALE, translation=(100, 0, 0))
    builder.add_instance(cb, name="ScaledRotated", matrix3x3=SCALE_THEN_ROTATE, translation=(200, 0, 0))

    path = os.path.join(FIXTURES_DIR, "_scale_test_tmp.skp")
    with open(path, "wb") as f:
        f.write(builder.to_bytes())

    def apply(m, t, pt):
        x, y, z = pt
        return (
            m[0] * x + m[1] * y + m[2] * z + t[0],
            m[3] * x + m[4] * y + m[5] * z + t[1],
            m[6] * x + m[7] * y + m[8] * z + t[2],
        )

    corners = [(x, y, z) for x in (0, 10) for y in (0, 10) for z in (0, 10)]

    def expected_bbox_mm(m, t):
        pts = [apply(m, t, c) for c in corners]
        xs, ys, zs = zip(*pts)
        MM = 25.4
        return (
            (min(xs) * MM, min(ys) * MM, min(zs) * MM),
            (max(xs) * MM, max(ys) * MM, max(zs) * MM),
        )

    expected = {
        "Identity": expected_bbox_mm(IDENTITY, (0, 0, 0)),
        "Scaled": expected_bbox_mm(SCALE, (100, 0, 0)),
        "ScaledRotated": expected_bbox_mm(SCALE_THEN_ROTATE, (200, 0, 0)),
    }

    doc = App.newDocument()
    try:
        importer.import_skp(path, doc, merge=True)
        objs = [o for o in doc.Objects if hasattr(o, "Shape")]
        assert len(objs) == 1, f"expected 1 layer object (no layers used), got {len(objs)}"
        all_pts = [(v.X, v.Y, v.Z) for v in objs[0].Shape.Vertexes]

        for name, (exp_min, exp_max) in expected.items():
            matches = [
                p for p in all_pts
                if all(exp_min[i] - 1e-2 <= p[i] <= exp_max[i] + 1e-2 for i in range(3))
            ]
            assert len(matches) >= 4, (
                f"non-uniform scale check failed for {name!r}: expected corners within "
                f"{exp_min} - {exp_max} (mm), found only {len(matches)} matching vertices - "
                f"full vertex list: {all_pts}"
            )
        print(f"check_nonuniform_scale: OK ({sorted(expected)}, all within expected bounding boxes)")
    finally:
        App.closeDocument(doc.Name)
        os.remove(path)


def check_arcs(fixture_name):
    """The loose arc in arcs_*.skp (centre 0,0,0; radius 10 in; 0 to 90 degrees) imports as ONE
    real arc edge with the right centre, radius and length, not as a polyline of straight edges;
    the disc and the half disc, which bound faces, stay faces."""
    path = os.path.join(FIXTURES_DIR, fixture_name)
    doc = App.newDocument()
    try:
        importer.import_skp(path, doc, merge=True)
        objs = [o for o in doc.Objects if hasattr(o, "Shape")]
        faces = [f for o in objs for f in o.Shape.Faces]
        face_edge_hashes = {e.hashCode() for f in faces for e in f.Edges}
        loose = [e for o in objs for e in o.Shape.Edges if e.hashCode() not in face_edge_hashes]
        assert len(faces) == 2, f"{fixture_name}: expected the disc and the half disc as faces, got {len(faces)}"
        assert len(loose) == 1, f"{fixture_name}: expected one loose edge (the arc), got {len(loose)}"
        arc = loose[0]
        circle = arc.Curve
        assert hasattr(circle, "Radius"), f"{fixture_name}: the loose arc imported as {type(circle).__name__}, not a circle"
        radius_mm = 10 * importer.INCH_TO_MM
        assert abs(circle.Radius - radius_mm) < 1e-6, f"{fixture_name}: radius {circle.Radius} != {radius_mm}"
        assert abs(circle.Center.x) < 1e-6 and abs(circle.Center.y) < 1e-6 and abs(circle.Center.z) < 1e-6, (
            f"{fixture_name}: centre {circle.Center}"
        )
        expected_length = radius_mm * math.pi / 2
        assert abs(arc.Length - expected_length) < 1e-3, f"{fixture_name}: arc length {arc.Length} != {expected_length}"
        # its two ends are SketchUp's own arc ends: (10, 0, 0) and (0, 10, 0) inches
        ends = sorted((round(v.X, 3), round(v.Y, 3), round(v.Z, 3)) for v in arc.Vertexes)
        assert ends == sorted([(round(radius_mm, 3), 0.0, 0.0), (0.0, round(radius_mm, 3), 0.0)]), f"{fixture_name}: ends {ends}"
        print(f"check_arcs({fixture_name}): OK (one real arc, radius {circle.Radius:.3f} mm, length {arc.Length:.3f} mm)")
    finally:
        App.closeDocument(doc.Name)


def check_scale_term(fixture_name):
    """A 100 in cube placed twice: once through the 3x3 (scale 0.01) and once through the
    matrix's scale term (index 12 = 0.01, translation 2000 in; openskp#444). SketchUp's own
    library reports both as 1 x 1 x 1 in cubes, at x = 0 and x = 20 in. The add-on used to
    ignore the scale term, which made the second cube 100 in wide at x = 2000 in."""
    path = os.path.join(FIXTURES_DIR, fixture_name)
    doc = App.newDocument()
    try:
        importer.import_skp(path, doc, merge=True)
        faces = [f for o in doc.Objects if hasattr(o, "Shape") for f in o.Shape.Faces]
        mm = importer.INCH_TO_MM
        cubes = {
            "via the 3x3": [f for f in faces if f.BoundBox.XMax < 2 * mm],
            "via the scale term": [f for f in faces if f.BoundBox.XMin > 19 * mm],
        }
        for how, cube_faces in cubes.items():
            assert len(cube_faces) == 6, f"{fixture_name}: cube placed {how}: {len(cube_faces)} faces, expected 6"
            box = cube_faces[0].BoundBox
            for f in cube_faces[1:]:
                box.add(f.BoundBox)
            x0 = 0.0 if how == "via the 3x3" else 20 * mm
            got = (box.XMin, box.XMax, box.YMin, box.YMax, box.ZMin, box.ZMax)
            want = (x0, x0 + mm, 0.0, mm, 0.0, mm)
            assert all(abs(g - w) < 1e-4 for g, w in zip(got, want)), (
                f"{fixture_name}: cube placed {how} spans {got} mm, expected {want}"
            )
        print(f"check_scale_term({fixture_name}): OK (both cubes 1 in, at x = 0 and 20 in)")
    finally:
        App.closeDocument(doc.Name)


def check_partial_read_warning():
    """When openskp reports a classic file whose root entity list stopped early
    (SkpModel.unread_root_entities / openskp.legacy warning, openskp#552),
    import_skp surfaces a warning in FreeCAD's console and records the unread
    count in last_import_stats, while working unchanged with older openskp
    releases that lack SkpModel.unread_root_entities."""
    import logging
    import tempfile

    import openskp

    path = os.path.join(FIXTURES_DIR, "arcs_2017.skp")
    orig_parse = openskp.SkpFile.parse
    orig_print_warning = App.Console.PrintWarning
    printed = []

    def record_warning(msg):
        printed.append(msg)
        orig_print_warning(msg)

    root_logger = logging.getLogger()
    saved_root_level = root_logger.level
    App.Console.PrintWarning = record_warning
    try:
        # 1. Attribute-only signal (SkpModel.unread_root_entities > 0, no log).
        def parse_attr_only(self):
            m = orig_parse(self)
            m.unread_root_entities = 6
            return m

        openskp.SkpFile.parse = parse_attr_only
        doc = App.newDocument()
        try:
            printed.clear()
            importer.import_skp(path, doc, merge=True)
            stats = importer.last_import_stats
            assert stats["unread_root_entities"] == 6, stats
            assert len(stats["warnings"]) == 1 and "read only in part" in stats["warnings"][0], stats
            assert any("read only in part" in m and "6" in m for m in printed), printed
        finally:
            App.closeDocument(doc.Name)

        # 2. Both openskp.legacy warning log and unread_root_entities attribute,
        # even when the root logger is silenced to ERROR: emitted once, not twice.
        def parse_both(self):
            m = orig_parse(self)
            m.unread_root_entities = 6
            logging.getLogger("openskp.legacy").warning(
                "Classic .skp root entity list stopped early after 4 entities "
                "(6 unread): this file was read only in part"
            )
            return m

        root_logger.setLevel(logging.ERROR)
        openskp.SkpFile.parse = parse_both
        doc = App.newDocument()
        try:
            printed.clear()
            importer.import_skp(path, doc, merge=False)
            stats = importer.last_import_stats
            assert stats["unread_root_entities"] == 6, stats
            assert len(stats["warnings"]) == 1 and "stopped early" in stats["warnings"][0], stats
            assert sum("read only in part" in m for m in printed) == 1, printed
        finally:
            App.closeDocument(doc.Name)

        # 3. End-to-end check on a truncated classic .skp file (openskp#552).
        openskp.SkpFile.parse = orig_parse
        root_logger.setLevel(saved_root_level)
        builder = openskp.create()
        builder.add_face([(0, 0, 0), (10, 0, 0), (10, 10, 0), (0, 10, 0)])
        builder.add_text("First", (0, 0, 0))
        builder.add_text("Broken", (5, 0, 0))
        builder.add_face([(20, 0, 0), (30, 0, 0), (30, 10, 0), (20, 10, 0)])
        raw = bytearray(builder.to_bytes())
        at = raw.find(b"\x01\xff\xfe\xff\x06B\x00")
        assert at >= 0
        raw[at : at + 4] = b"\x00\x00\x00\x00"
        with tempfile.TemporaryDirectory() as tmp:
            broken = os.path.join(tmp, "partial.skp")
            with open(broken, "wb") as f:
                f.write(raw)
            doc = App.newDocument()
            try:
                printed.clear()
                importer.import_skp(broken, doc, merge=True)
                stats = importer.last_import_stats
                assert stats["unread_root_entities"] > 0, stats
                assert any("read only in part" in m for m in stats["warnings"]), stats
                assert any("read only in part" in m for m in printed), printed
            finally:
                App.closeDocument(doc.Name)
    finally:
        openskp.SkpFile.parse = orig_parse
        root_logger.setLevel(saved_root_level)
        App.Console.PrintWarning = orig_print_warning
    print("check_partial_read_warning: OK")


def check_placed_copies_share_geometry():
    """freecad-openskp#79: a 174 MB model never finished importing because every
    placed copy of a component, at every nesting level, was a full copy of its
    geometry. Copies that are only moved or rotated now share it; a scaled copy
    still gets its own scaled geometry. Positions are checked against matrices
    this test authors, also after saving and reopening the document."""
    import openskp

    builder = openskp.create()
    with builder.add_component_definition("Tile") as tile:
        tile.add_face([(0, 0, 0), (10, 0, 0), (10, 10, 0), (0, 10, 0)])
    ROT_Z = (0, -1, 0, 1, 0, 0, 0, 0, 1)  # 90deg about Z
    with builder.add_component_definition("Pair") as pair:
        pair.add_instance(tile, translation=(0, 0, 0))
        pair.add_instance(tile, matrix3x3=ROT_Z, translation=(40, 0, 0))
    builder.add_instance(pair, translation=(0, 0, 0))
    builder.add_instance(pair, translation=(0, 100, 0))
    builder.add_instance(tile, matrix3x3=(2, 0, 0, 0, 2, 0, 0, 0, 2), translation=(200, 0, 0))

    path = os.path.join(FIXTURES_DIR, "_shared_copies_tmp.skp")
    saved = os.path.join(FIXTURES_DIR, "_shared_copies_tmp.FCStd")
    with open(path, "wb") as f:
        f.write(builder.to_bytes())

    MM = importer.INCH_TO_MM
    square = [(0, 0), (10, 0), (10, 10), (0, 10)]
    rotated = [(40 - y, x) for x, y in square]
    expected = sorted(
        [(x * MM, y * MM) for x, y in square]
        + [(x * MM, y * MM) for x, y in rotated]
        + [(x * MM, (y + 100) * MM) for x, y in square]
        + [(x * MM, (y + 100) * MM) for x, y in rotated]
        + [((200 + 2 * x) * MM, 2 * y * MM) for x, y in square]
    )

    def corners(shape):
        return sorted((round(v.X, 6), round(v.Y, 6)) for f in shape.Faces for v in f.Vertexes)

    def same_points(got, want):
        return len(got) == len(want) and all(
            abs(a[0] - b[0]) < 1e-6 and abs(a[1] - b[1]) < 1e-6 for a, b in zip(got, want, strict=True)
        )

    doc = App.newDocument()
    try:
        importer.import_skp(path, doc, merge=True)
        objs = [o for o in doc.Objects if hasattr(o, "Shape")]
        assert len(objs) == 1, f"expected 1 layer object, got {len(objs)}"
        faces = objs[0].Shape.Faces
        assert len(faces) == 5, f"expected 5 faces, got {len(faces)}"
        assert same_points(corners(objs[0].Shape), expected), (corners(objs[0].Shape), expected)
        area = 10 * MM * 10 * MM
        small = [f for f in faces if abs(f.Area - area) < 1e-6]
        big = [f for f in faces if abs(f.Area - 4 * area) < 1e-6]
        assert len(small) == 4 and len(big) == 1, [f.Area for f in faces]
        assert all(f.isPartner(small[0]) for f in small), "moved and rotated copies should share one face"
        assert not big[0].isPartner(small[0]), "the scaled copy needs its own scaled face"
        doc.saveAs(saved)
    finally:
        App.closeDocument(doc.Name)
        os.remove(path)
    doc = App.openDocument(saved)
    try:
        objs = [o for o in doc.Objects if hasattr(o, "Shape")]
        assert same_points(corners(objs[0].Shape), expected), "positions changed after reopening"
    finally:
        App.closeDocument(doc.Name)
        os.remove(saved)
    print("check_placed_copies_share_geometry: OK (4 shared copies, 1 scaled copy, same after reopening)")


def _main():
    _checked = 0
    for _name in os.listdir(FIXTURES_DIR):
        if _name.endswith(".skp"):
            check(_name)
            _checked += 1
    assert _checked == len(EXPECTED), (
        f"expected to check {len(EXPECTED)} fixtures, found {_checked} .skp files in {FIXTURES_DIR}"
    )
    check_nonuniform_scale()
    check_placed_copies_share_geometry()
    check_arcs("arcs_2017.skp")
    check_arcs("arcs_2021.skp")
    check_scale_term("instance_scale_term_2021.skp")
    check_scale_term("instance_scale_term_v6.skp")
    check_partial_read_warning()


# Note: freecadcmd runs a script file as a module named after the file
# (e.g. "test_import"), not "__main__" like a normal Python interpreter -
# so this runs unconditionally at import time rather than behind an
# `if __name__ == "__main__"` guard, which would silently never fire here.
# It also exits 0 when the script raises, so a failure has to end the process
# itself: _harness.run does.
_harness.run(_main)
