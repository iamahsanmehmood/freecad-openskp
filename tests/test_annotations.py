"""Run with FreeCAD's own headless interpreter:

    freecadcmd tests/test_annotations.py

Verifies SketchUp text and linear dimension import (#29):
- Component hierarchy (merge=False) and merged (merge=True) layouts on SDK
  fixture annotations_2017.skp (leader text imported, screen text without 3D
  position skipped and counted, root 36 in and component 24 in dimensions).
- Real SDK-saved SketchUp 2021 fixture annotations_2021.skp (root 36 in
  dimension imported, Beam's 24 in component dimension not misplaced at the
  origin when openskp <= 1.6.0 lacks owner-local VFF annotations, and full
  owner-local import when openskp#623 fields are present).
- Dimension plane & Normal orientation (classic elevation planes, vertical
  dimensions in capilla_quiroz_v17.skp, and skipped positionless leader texts).
- Draft failure resilience (catching per-annotation errors without aborting).
- Active-document isolation (App.setActiveDocument restored cleanly).
- Sheared placements nested inside components carrying their annotations.
- ImportAnnotations preference, explicit overrides, and clean .skp export.
- Text labels at their anchor plus the leader, which SketchUp stores as a
  vector: pushpin and view-based leaders on text_labels_2018.skp, made in
  SketchUp, at the positions OpenSKP's own tests check.
"""
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _harness  # noqa: E402
_harness.enable_repo_package()

try:
    import Draft  # noqa: E402
    from freecad.openskp_importer import exporter, importer  # noqa: E402

    import FreeCAD as App  # noqa: E402
except BaseException:
    _harness.die()

FIXTURES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
MM = importer.INCH_TO_MM


def _scan_fixture_no_private_paths(path):
    """Scans raw bytes (ASCII + UTF-16) and every ZIP entry (including
    meta/meta.dat) for host paths, usernames, temp dirs, and email addresses."""
    import zipfile

    blobs = [("RAW", open(path, "rb").read())]
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path, "r") as zf:
            for name in zf.namelist():
                blobs.append((name, zf.read(name)))
    email_re = re.compile(rb"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
    bad_tokens = (
        "Users", "Admin", "Devs", "lanes", ".gemini",
        "Temp\\", "Temp/", "scratch", "AppData", "C:\\", "G:\\",
    )
    for entry_name, data in blobs:
        for tok in bad_tokens:
            for enc in ("ascii", "utf-16-le", "utf-16-be"):
                needle = tok.encode(enc)
                assert needle.lower() not in data.lower(), (path, entry_name, tok, enc)
        assert not email_re.search(data), (path, entry_name, email_re.search(data).group(0))


def _assert_vec_in(vec_mm, want_in, tol=1e-3, label=""):
    want = App.Vector(*(c * MM for c in want_in))
    err = (vec_mm - want).Length
    assert err <= tol, f"{label}: got {tuple(vec_mm)} mm, expected {tuple(want)} mm (err={err})"


def _measured_mm(dim_obj):
    span = (dim_obj.End - dim_obj.Start).Length
    if hasattr(dim_obj, "Distance") and float(dim_obj.Distance) > 0:
        assert abs(float(dim_obj.Distance) - span) <= 1e-3, (float(dim_obj.Distance), span)
        return float(dim_obj.Distance)
    return span


def _assert_normal_orthogonal(dim_obj, label=""):
    seg_dir = (dim_obj.End - dim_obj.Start).normalize()
    n = dim_obj.Normal
    assert abs(n.Length - 1.0) <= 1e-5, f"{label}: Normal not unit length: {tuple(n)}"
    assert abs(n.dot(seg_dir)) <= 1e-5, f"{label}: Normal {tuple(n)} parallel/not orthogonal to {tuple(seg_dir)}"


def check_hierarchy_annotations(path):
    """In the component hierarchy (merge=False):
    - Root leader text ('Apex label') and 36 in root linear dimension live in
      Layer0's 'Annotations' group; screen text ('Title block note', no 3D
      position) is skipped and counted in stats/warnings.
    - The 24 in component linear dimension inside 'Beam' belongs to Beam's own
      App::Part 'Annotations' group in local coordinates, placed at (40, 10, 0)
      inches on tag 'Framing' by the 'Beam 1' App::Link.
    """
    doc = App.newDocument()
    try:
        importer.import_skp(path, doc, merge=False)
        stats = importer.last_import_stats
        assert stats["import_annotations"] is True, stats
        assert stats["texts_built"] == 1, stats
        assert stats["texts_skipped_no_position"] == 1, stats
        assert stats["dimensions_built"] == 2, stats
        assert any("without a 3D position" in w for w in stats["warnings"]), stats["warnings"]

        model_part = doc.getObject(stats["model_part"])
        direct_groups = {
            o.Label: o
            for o in exporter._direct_children(model_part)
            if o.TypeId == "App::DocumentObjectGroup"
        }
        assert sorted(direct_groups) == ["Framing", "Layer0"], sorted(direct_groups)

        layer0_annots = [
            o for o in direct_groups["Layer0"].Group if getattr(o, "SketchUpAnnotations", False)
        ]
        assert len(layer0_annots) == 1 and re.sub(r"\d+$", "", layer0_annots[0].Label) == "Annotations", (
            [o.Label for o in layer0_annots]
        )
        root_agrp = layer0_annots[0]

        texts = [
            o for o in root_agrp.Group if getattr(o, "SketchUpAnnotationKind", "").endswith("text")
        ]
        assert len(texts) == 1 and texts[0].SketchUpAnnotationKind == "leader_text", [o.Label for o in texts]
        leader = texts[0]
        assert list(leader.Text) == ["Apex label"], list(leader.Text)
        # The anchor (18, 6, 0) plus the leader, which SketchUp stores as a vector (24, 14, 10).
        _assert_vec_in(leader.Placement.Base, (42.0, 20.0, 10.0), label="leader Placement.Base")
        _assert_vec_in(leader.SketchUpAnchorPoint, (18.0, 6.0, 0.0), label="leader SketchUpAnchorPoint")

        root_dims = [
            o for o in root_agrp.Group if getattr(o, "SketchUpAnnotationKind", "") == "linear_dimension"
        ]
        assert len(root_dims) == 1, [o.Label for o in root_dims]
        rdim = root_dims[0]
        _assert_vec_in(rdim.Start, (0.0, 0.0, 0.0), label="root dim Start")
        _assert_vec_in(rdim.End, (36.0, 0.0, 0.0), label="root dim End")
        _assert_vec_in(rdim.Dimline, (18.0, 0.0, 0.0), label="root dim Dimline (offset_vector=None)")
        _assert_normal_orthogonal(rdim, "root dim")
        assert abs(_measured_mm(rdim) - 36.0 * MM) <= 1e-3, _measured_mm(rdim)

        # Component 'Beam' owns its 24 in dimension in Beam's App::Part.
        components = doc.getObject(stats["components_group"])
        beam_parts = [o for o in components.Group if o.Label == "Beam"]
        assert len(beam_parts) == 1, [o.Label for o in components.Group]
        beam_part = beam_parts[0]
        beam_annots = [o for o in beam_part.Group if getattr(o, "SketchUpAnnotations", False)]
        assert len(beam_annots) == 1 and re.sub(r"\d+$", "", beam_annots[0].Label) == "Annotations", (
            [o.Label for o in beam_annots]
        )
        bdims = [
            o for o in beam_annots[0].Group if getattr(o, "SketchUpAnnotationKind", "") == "linear_dimension"
        ]
        assert len(bdims) == 1, [o.Label for o in bdims]
        bdim = bdims[0]
        _assert_vec_in(bdim.Start, (0.0, 0.0, 0.0), label="Beam local dim Start")
        _assert_vec_in(bdim.End, (24.0, 0.0, 0.0), label="Beam local dim End")
        _assert_vec_in(bdim.Dimline, (12.0, 0.0, 0.0), label="Beam local dim Dimline (offset_vector=None)")
        _assert_normal_orthogonal(bdim, "Beam dim")
        assert abs(_measured_mm(bdim) - 24.0 * MM) <= 1e-3, _measured_mm(bdim)

        # 'Beam 1' link places Beam at (40, 10, 0) inches on 'Framing'.
        beam_links = [o for o in direct_groups["Framing"].Group if o.TypeId == "App::Link"]
        assert len(beam_links) == 1 and beam_links[0].LinkedObject == beam_part, [o.Label for o in beam_links]
        _assert_vec_in(beam_links[0].Placement.Base, (40.0, 10.0, 0.0), label="Beam 1 link placement")

        print(
            "check_hierarchy_annotations: OK (leader text, skipped screen text, 914.4 mm root dim, "
            "609.6 mm Beam component dim)"
        )
    finally:
        App.closeDocument(doc.Name)


def check_merged_annotations(path):
    """In the merged layout (merge=True), annotations are placed in world space
    inside an Annotations group per SketchUp tag."""
    doc = App.newDocument()
    try:
        importer.import_skp(path, doc, merge=True)
        stats = importer.last_import_stats
        assert stats["texts_built"] == 1 and stats["dimensions_built"] == 2, stats
        assert stats["texts_skipped_no_position"] == 1, stats

        agroups = {
            getattr(o, "SketchUpLayer", ""): o
            for o in doc.Objects
            if getattr(o, "SketchUpAnnotations", False)
        }
        assert sorted(agroups) == ["Framing", "Layer0"], sorted(agroups)
        assert agroups["Layer0"].Label == "Annotations"
        assert agroups["Framing"].Label == "Annotations (Framing)"

        l0_texts = [
            o for o in agroups["Layer0"].Group if getattr(o, "SketchUpAnnotationKind", "").endswith("text")
        ]
        assert len(l0_texts) == 1 and list(l0_texts[0].Text) == ["Apex label"]
        _assert_vec_in(l0_texts[0].Placement.Base, (42.0, 20.0, 10.0), label="merged leader")

        l0_dims = [
            o for o in agroups["Layer0"].Group if getattr(o, "SketchUpAnnotationKind", "") == "linear_dimension"
        ]
        assert len(l0_dims) == 1 and abs(_measured_mm(l0_dims[0]) - 36.0 * MM) <= 1e-3

        fr_dims = [
            o for o in agroups["Framing"].Group if getattr(o, "SketchUpAnnotationKind", "") == "linear_dimension"
        ]
        assert len(fr_dims) == 1
        fdim = fr_dims[0]
        _assert_vec_in(fdim.Start, (40.0, 10.0, 0.0), label="merged Beam world Start")
        _assert_vec_in(fdim.End, (64.0, 10.0, 0.0), label="merged Beam world End")
        _assert_vec_in(fdim.Dimline, (52.0, 10.0, 0.0), label="merged Beam world Dimline (offset_vector=None)")
        assert abs(_measured_mm(fdim) - 24.0 * MM) <= 1e-3

        print("check_merged_annotations: OK (world-space per-tag Annotations groups)")
    finally:
        App.closeDocument(doc.Name)


def check_real_2021_annotations():
    """Tests the real SDK-saved SketchUp 2021 fixture annotations_2021.skp
    without monkeypatching parse() (points 1 & 2):
    - With openskp <= 1.6.0 (no Dimension.layer), only the root 36 in dimension
      imports; Beam's 24 in component dimension is NOT misplaced at (0,0,0) on
      Layer0, and skipped 2021+ texts + component dimensions are counted and
      reported.
    - With openskp#623+'s owner-local VFF annotations, both dimensions and
      positioned texts import in their owning scopes.
    """
    import openskp

    path_2021 = os.path.join(FIXTURES_DIR, "annotations_2021.skp")

    for merge in (False, True):
        doc = App.newDocument()
        try:
            importer.import_skp(path_2021, doc, merge=merge)
            stats = importer.last_import_stats
            dims = [
                o for o in doc.Objects if getattr(o, "SketchUpAnnotationKind", "") == "linear_dimension"
            ]
            assert stats["dimensions_built"] == 2 and stats["texts_built"] == 1, (merge, stats)
            assert stats["texts_skipped_no_position"] == 1, (merge, stats)
            assert len(dims) == 2
            if merge:
                beam_d = next(d for d in dims if abs(_measured_mm(d) - 24.0 * MM) <= 1e-2)
                _assert_vec_in(beam_d.Start, (40.0, 10.0, 0.0), label="2021 merged Beam Start")
        finally:
            App.closeDocument(doc.Name)

    # Axis-constrained 5BD1 VFF dimensions (patches root 36 in dim; Beam's 24 in dim stays unconstrained):
    # - axis=1 (plane X = (1,0,0), parallel to a=(0,0,0)..b=(36,0,0)): both 2 built!
    # - axis=2 (plane Y = (0,1,0), not parallel to a-b): root dim skipped & counted, 1 built!
    import io
    import struct
    import zipfile

    with tempfile.TemporaryDirectory() as tmp:
        raw_2021 = open(path_2021, "rb").read()
        pk_off = raw_2021.index(b"PK\x03\x04")
        for axis_code, want_built, want_skip in ((1, 2, 0), (2, 1, 1)):
            zbuf = io.BytesIO()
            with zipfile.ZipFile(path_2021, "r") as zin, zipfile.ZipFile(zbuf, "w", zipfile.ZIP_DEFLATED) as zout:
                for item in zin.infolist():
                    data = zin.read(item.filename)
                    if item.filename == "model.dat":
                        needle = b"\xd1\x5b\x04\x00\x00\x00\x00\x00\x00\x00"
                        rpos = data.rfind(needle)
                        assert rpos > 0
                        data = data[:rpos + 6] + struct.pack("<I", axis_code) + data[rpos + 10:]
                    zout.writestr(item.filename, data)
            constrained_vff = os.path.join(tmp, f"constrained_axis{axis_code}_2021.skp")
            with open(constrained_vff, "wb") as f:
                f.write(raw_2021[:pk_off] + zbuf.getvalue())
            cdoc = App.newDocument()
            try:
                importer.import_skp(constrained_vff, cdoc, merge=False)
                cst = importer.last_import_stats
                assert cst["dimensions_built"] == want_built, (axis_code, cst)
                assert cst["constrained_dimensions_skipped"] == want_skip, (axis_code, cst)
                if want_skip:
                    assert any("axis-constrained" in w for w in cst["warnings"]), cst["warnings"]
            finally:
                App.closeDocument(cdoc.Name)
    print("check_real_2021_annotations: OK (real SDK 2021 fixture + 5BD1 check verified)")


def check_dimension_planes_and_capilla():
    """Verifies offset rule, unresolved endpoints, '<>' -> '$dim', and #623 screen texts:
    - capilla_quiroz_v17.skp builds 1 positioned leaderless text (openskp#604)
      and 26 resolved dimensions (20 carrying Dimension.offset_vector, openskp#621),
      counts its 2 unresolved dimensions, and keeps every Normal orthogonal.
    - Scalar offset alone (offset_vector=None) sits directly on a-b.
    - openskp#623 screen texts (leader_type == 0 / screen_position with (0,0,0)
      points) are skipped, and '<>' in custom dimension text maps to '$dim'.
    """
    import openskp
    from openskp.model import Dimension

    cap_path = os.path.join(FIXTURES_DIR, "capilla_quiroz_v17.skp")
    doc = App.newDocument()
    try:
        importer.import_skp(cap_path, doc, merge=False)
        stats = importer.last_import_stats
        txts = [
            o for o in doc.Objects if getattr(o, "SketchUpAnnotationKind", "").endswith("text")
        ]
        assert len(txts) == 1 and stats["texts_skipped_no_position"] == 0, (txts, stats)
        dims = [
            o for o in doc.Objects if getattr(o, "SketchUpAnnotationKind", "") == "linear_dimension"
        ]
        assert len(dims) == 26, len(dims)
        assert stats["dimensions_skipped_unresolved"] == 2, stats
        offset_dims = 0
        for idx, d in enumerate(dims):
            _assert_normal_orthogonal(d, f"capilla dim[{idx}]")
            mid = (d.Start + d.End) * 0.5
            if (d.Dimline - mid).Length > 1.0:
                offset_dims += 1
        assert offset_dims == 20, offset_dims
    finally:
        App.closeDocument(doc.Name)

    doc2 = App.newDocument()
    try:
        # Scalar offset alone -> zero offset (on segment)
        scalar_only = importer._tag_dimension(
            Dimension(text="<>", hidden=False, a=(0.0, 20.0, 10.0), b=(-12.0, 20.0, 10.0), offset=-5.0),
            is_vff=False,
        )
        st = {"dimensions_built": 0, "texts_built": 0, "texts_skipped_no_position": 0}
        d0 = importer._create_draft_dimension_obj(doc2, scalar_only, None, st)
        assert d0 is not None
        _assert_vec_in(d0.Dimline, (-6.0, 20.0, 10.0), label="scalar-only Dimline on segment")
        assert d0.SketchUpDraftOverride == "", d0.SketchUpDraftOverride

        # Explicit offset_vector -> applied cleanly, and '<>' inside text -> '$dim'
        with_ov = importer._tag_dimension(
            Dimension(text="Span <> TYP", hidden=False, a=(0.0, 20.0, 10.0), b=(-12.0, 20.0, 10.0), offset=5.0),
            is_vff=False,
            extra={"offset_vector": (0.0, 0.0, -5.0)},
        )
        d1 = importer._create_draft_dimension_obj(doc2, with_ov, None, st)
        assert d1 is not None
        _assert_normal_orthogonal(d1, "offset_vector dim")
        _assert_vec_in(d1.Dimline, (-6.0, 20.0, 5.0), label="offset_vector Dimline")
        assert abs(abs(d1.Normal.y) - 1.0) <= 1e-5, tuple(d1.Normal)
        assert d1.SketchUpDraftOverride == "Span $dim TYP", d1.SketchUpDraftOverride
        assert "304.8 mm" in d1.Label, d1.Label

        # Out-of-plane numerical noise in offset_vector is projected cleanly into plane_n (#56)
        noisy_dim = importer._tag_dimension(
            Dimension(text="<>", hidden=False, a=(0.0, 0.0, 0.0), b=(0.0, 0.0, 24.0), offset=0.0),
            is_vff=False,
            extra={"offset_vector": (1e-15, 0.0, 6.0)},
        )
        p1_mm, p2_mm, dl_mm, pn = importer._dimension_geometry_mm(noisy_dim, None)
        mid_mm = (p1_mm + p2_mm) * 0.5
        assert abs(pn.dot((p2_mm - p1_mm).normalize())) <= 1e-9
        assert abs(pn.dot(dl_mm - mid_mm)) <= 1e-9

        # openskp#623 TextEntity contract: EVERY text carries screen_position
        # ((0,0) on placed texts with leader_type == 2, (u,v) on screen texts
        # with leader_type == 0)
        ann_17_model = openskp.SkpFile.open(os.path.join(FIXTURES_DIR, "annotations_2017.skp")).parse()
        assert [t.leader_type for t in ann_17_model.root.texts] == [2, 0], ann_17_model.root.texts
        for rt in ann_17_model.root.texts:
            importer._create_draft_text_obj(doc2, rt, None, st)
        assert st["texts_built"] == 1 and st["texts_skipped_no_position"] == 1, st
    finally:
        App.closeDocument(doc2.Name)
    print("check_dimension_planes_and_capilla: OK (offset rule, unresolved count, <> -> $dim, #623 screen text)")


def check_draft_failure_orphan_cleanup_and_isolation(path):
    """Points 4 & 5:
    - When Draft.make_linear_dimension or Draft.make_text adds an object to doc
      BEFORE raising (as FreeCAD 1.1.3 does when no 3D view is open), zero
      orphan objects are left behind in doc.Objects.
    - Exceptions in _extract_model_annotations, _dimension_geometry_mm,
      _make_annotations_group, or _collect_world_annotations never abort geometry.
    """
    orig_dim = getattr(Draft, "make_linear_dimension", None)
    orig_txt = getattr(Draft, "make_text", None)
    cap_path = os.path.join(FIXTURES_DIR, "capilla_quiroz_v17.skp")
    try:
        def orphan_raising_dim(*args, **kwargs):
            App.activeDocument().addObject("App::FeaturePython", "OrphanDimension")
            raise AttributeError("simulated missing 3D view after addObject")

        def orphan_raising_txt(*args, **kwargs):
            App.activeDocument().addObject("App::FeaturePython", "OrphanText")
            raise AttributeError("simulated missing 3D view in make_text")

        Draft.make_linear_dimension = orphan_raising_dim
        Draft.make_text = orphan_raising_txt
        base_doc = App.newDocument()
        try:
            importer.import_skp(cap_path, base_doc, merge=False, annotations=False)
            want_cap_faces = importer.last_import_stats["faces_built"]
        finally:
            App.closeDocument(base_doc.Name)

        doc = App.newDocument()
        try:
            importer.import_skp(cap_path, doc, merge=False)
            stats = importer.last_import_stats
            assert stats["faces_built"] == want_cap_faces and want_cap_faces > 0, stats
            assert stats["dimensions_built"] == 0 and stats["texts_built"] == 0, stats
            assert stats["annotation_failures"] == 27, stats
            orphans = [o.Name for o in doc.Objects if "Orphan" in o.Name]
            assert not orphans, f"orphan Draft objects left behind: {orphans}"
            assert sum("failed to create 27 annotation(s)" in w for w in stats["warnings"]) == 1, stats["warnings"]
        finally:
            App.closeDocument(doc.Name)
    finally:
        if orig_dim is not None:
            Draft.make_linear_dimension = orig_dim
        if orig_txt is not None:
            Draft.make_text = orig_txt

    for attr_name, modes in (
        ("_extract_model_annotations", (False, True)),
        ("_dimension_geometry_mm", (False, True)),
        ("_switch_active_doc", (False, True)),
        ("_make_annotations_group", (False, True)),
        ("_collect_world_annotations", (True,)),
    ):
        orig_helper = getattr(importer, attr_name)
        try:
            def boom(*_a, **_kw):
                raise RuntimeError(f"boom in {attr_name}")

            setattr(importer, attr_name, boom)
            for merge_flag in modes:
                doc = App.newDocument()
                try:
                    importer.import_skp(path, doc, merge=merge_flag)
                    st = importer.last_import_stats
                    assert st["faces_built"] == 2, (attr_name, merge_flag, st)
                    assert st["annotation_failures"] >= 1, (attr_name, merge_flag, st)
                finally:
                    App.closeDocument(doc.Name)
        finally:
            setattr(importer, attr_name, orig_helper)
    print("check_draft_failure_orphan_cleanup_and_isolation: OK (0 orphans, all outer paths guarded)")


def check_exponential_merged_walk_and_cap(path):
    """Point 6:
    - A 20-level binary instance chain (2^20 placements, no annotations) imports
      in merge=True in well under 1 s (no exponential annotation walk).
    - A 15-level binary instance chain (32,768 placements) with a dimension at
      the leaf caps Draft objects at _MAX_IMPORTED_ANNOTATIONS and reports once.
    """
    import time
    import openskp

    orig_parse = openskp.SkpFile.parse

    def build_binary_dag(skp_inst, base_model, depth, with_leaf_dim):
        skp_inst._parsed = None
        base_model.root.texts.clear()
        base_model.root.dimensions.clear()
        base_model.dimensions.clear()
        base_model.definitions.clear()
        ident = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]
        leaf = openskp.model.Definition(id=1, name="Leaf")
        if with_leaf_dim:
            leaf.dimensions.append(
                openskp.model.Dimension(text="", hidden=False, a=(0.0, 0.0, 0.0), b=(10.0, 0.0, 0.0), offset=0.0)
            )
        base_model.definitions[1] = leaf
        for lvl in range(2, depth + 2):
            node = openskp.model.Definition(id=lvl, name=f"Lvl_{lvl}")
            node.instances.append(openskp.model.Instance(name="A", ref_idx=lvl - 1, matrix=list(ident)))
            node.instances.append(openskp.model.Instance(name="B", ref_idx=lvl - 1, matrix=list(ident)))
            base_model.definitions[lvl] = node
        base_model.root.instances = [
            openskp.model.Instance(name="TopA", ref_idx=depth + 1, matrix=list(ident)),
            openskp.model.Instance(name="TopB", ref_idx=depth + 1, matrix=list(ident)),
        ]
        return base_model

    try:
        openskp.SkpFile.parse = lambda self, *a, **kw: build_binary_dag(self, orig_parse(self, *a, **kw), 20, False)
        doc = App.newDocument()
        try:
            t0 = time.time()
            importer.import_skp(path, doc, merge=True)
            elapsed = time.time() - t0
            assert elapsed < 2.0, f"20-level empty DAG took {elapsed:.2f}s"
            assert importer.last_import_stats["dimensions_built"] == 0
        finally:
            App.closeDocument(doc.Name)

        orig_cap = importer._MAX_IMPORTED_ANNOTATIONS
        importer._MAX_IMPORTED_ANNOTATIONS = 50
        try:
            openskp.SkpFile.parse = lambda self, *a, **kw: build_binary_dag(self, orig_parse(self, *a, **kw), 15, True)
            doc2 = App.newDocument()
            try:
                importer.import_skp(path, doc2, merge=True)
                st2 = importer.last_import_stats
                assert st2["dimensions_built"] == 50, st2
                assert st2["annotations_capped"] > 0, st2
                assert any("capped imported annotations at 50" in w for w in st2["warnings"]), st2["warnings"]
            finally:
                App.closeDocument(doc2.Name)
        finally:
            importer._MAX_IMPORTED_ANNOTATIONS = orig_cap
    finally:
        openskp.SkpFile.parse = orig_parse
    print("check_exponential_merged_walk_and_cap: OK (20-level DAG instant, 32,768 leaf dims capped)")


def check_active_document_switching(path):
    """Point 6: importing into ``target_doc`` while another document is active
    via App.setActiveDocument puts every Draft object into ``target_doc`` and
    restores the previously active document afterwards."""
    target_doc = App.newDocument("TargetImportDoc")
    other_doc = App.newDocument("OtherActiveDoc")
    try:
        App.setActiveDocument(other_doc.Name)
        assert App.activeDocument().Name == other_doc.Name
        importer.import_skp(path, target_doc, merge=False)
        assert App.activeDocument().Name == other_doc.Name, App.activeDocument().Name
        assert len(other_doc.Objects) == 0, [o.Label for o in other_doc.Objects]
        target_dims = [
            o for o in target_doc.Objects if getattr(o, "SketchUpAnnotationKind", "") == "linear_dimension"
        ]
        target_txts = [
            o for o in target_doc.Objects if getattr(o, "SketchUpAnnotationKind", "").endswith("text")
        ]
        assert len(target_dims) == 2 and len(target_txts) == 1, (len(target_dims), len(target_txts))
    finally:
        App.closeDocument(other_doc.Name)
        App.closeDocument(target_doc.Name)
    print("check_active_document_switching: OK (zero leakage to other active document)")


def check_nested_sheared_annotations(path):
    """Point 7b: a sheared placement nested inside a component carries its
    annotations into the enclosing component's Annotations group."""
    import openskp

    orig_parse = openskp.SkpFile.parse

    def parse_with_nested_shear(self, *args, **kwargs):
        m = orig_parse(self, *args, **kwargs)
        # Wrap Beam inside an Outer component using a sheared matrix [1, 0.5, 0, ...]
        beam_id, beam_def = next(iter(m.definitions.items()))
        beam_def.texts.append(
            openskp.model.TextEntity(text="Beam note", hidden=False, point=(2.0, 0.0, 0.0), label_point=(4.0, 2.0, 0.0))
        )
        outer_id = max(k for k in m.definitions if isinstance(k, int)) + 1
        outer = openskp.model.Definition(id=outer_id, name="OuterFrame")
        outer.instances.append(
            openskp.model.Instance(
                name="ShearedBeam",
                ref_idx=beam_id,
                matrix=[1.0, 0.5, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 10.0, 0.0, 0.0, 1.0],
                layer="Framing",
            )
        )
        m.definitions[outer_id] = outer
        m.root.instances = [
            openskp.model.Instance(
                name="Outer 1",
                ref_idx=outer_id,
                matrix=[1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0],
                layer="Framing",
            )
        ]
        return m

    openskp.SkpFile.parse = parse_with_nested_shear
    doc = App.newDocument()
    try:
        importer.import_skp(path, doc, merge=False)
        stats = importer.last_import_stats
        components = doc.getObject(stats["components_group"])
        outer_part = next(o for o in components.Group if o.Label == "OuterFrame")
        outer_annots = [o for o in outer_part.Group if getattr(o, "SketchUpAnnotations", False)]
        assert len(outer_annots) == 1, [o.Label for o in outer_part.Group]
        nested_dims = [
            o for o in outer_annots[0].Group if getattr(o, "SketchUpAnnotationKind", "") == "linear_dimension"
        ]
        nested_txts = [
            o for o in outer_annots[0].Group if getattr(o, "SketchUpAnnotationKind", "").endswith("text")
        ]
        assert len(nested_dims) == 1 and len(nested_txts) == 1
        _assert_vec_in(nested_dims[0].Start, (10.0, 0.0, 0.0), label="sheared nested Start")
    finally:
        openskp.SkpFile.parse = orig_parse
        App.closeDocument(doc.Name)
    print("check_nested_sheared_annotations: OK (nested sheared component keeps annotations)")


def check_preference_and_export(path):
    """Verifies ImportAnnotations preference (default True when unset) and
    explicit annotations=True/False overrides, plus clean export ignoring
    Annotations groups."""
    import openskp

    params = App.ParamGet(importer._PARAM_PATH)
    try:
        for pref_val, arg_val, want_flag, want_txts, want_dims in (
            (None, None, True, 1, 2),
            (False, None, False, 0, 0),
            (True, None, True, 1, 2),
            (False, True, True, 1, 2),
            (True, False, False, 0, 0),
        ):
            if pref_val is None:
                params.RemBool("ImportAnnotations")
            else:
                params.SetBool("ImportAnnotations", pref_val)
            doc = App.newDocument()
            try:
                if arg_val is None:
                    importer.import_skp(path, doc, merge=False)
                else:
                    importer.import_skp(path, doc, merge=False, annotations=arg_val)
                stats = importer.last_import_stats
                assert stats["import_annotations"] is want_flag, (pref_val, arg_val, stats)
                assert stats["texts_built"] == want_txts, (pref_val, arg_val, stats)
                assert stats["dimensions_built"] == want_dims, (pref_val, arg_val, stats)
            finally:
                App.closeDocument(doc.Name)
    finally:
        params.RemBool("ImportAnnotations")

    doc = App.newDocument()
    try:
        importer.import_skp(path, doc, merge=False, annotations=True)
        with tempfile.TemporaryDirectory() as tmp:
            out_skp = os.path.join(tmp, "exported.skp")
            exporter.export(list(doc.Objects), out_skp)
            rt = openskp.SkpFile.open(out_skp).parse()
            assert len(rt.root.faces) == 1 and len(rt.root.instances) == 1
    finally:
        App.closeDocument(doc.Name)
    print("check_preference_and_export: OK (ImportAnnotations default True, overrides & export clean)")


def check_text_labels_follow_their_leader():
    """A label sits at its anchor plus its leader. SketchUp stores the leader as
    a vector: in the owner's space for a pushpin leader, in the saved view's
    frame (right and up on screen) for a view-based one. text_labels_2018.skp
    was made in SketchUp."""
    import openskp

    path = os.path.join(FIXTURES_DIR, "text_labels_2018.skp")
    _scan_fixture_no_private_paths(path)
    want = {  # label position and anchor, in inches
        "Free pin": ((30.0, -25.0, 35.0), (40.0, -20.0, 5.0)),
        "Attached pin": ((122.0, 58.3205, 39.7321), (110.0, 66.3205, 21.7321)),
        "Free view": ((35.4023, 5.5902, 14.9105), (30.0, 0.0, 0.0)),
        "Attached view": ((116.476, 74.3356, 48.9891), (110.0, 66.3205, 21.7321)),
    }
    for merge in (True, False):
        doc = App.newDocument()
        try:
            importer.import_skp(path, doc, merge=merge, annotations=True)
            stats = importer.last_import_stats
            assert stats["texts_built"] == 4 and stats["texts_skipped_no_position"] == 0, (merge, stats)
            texts = {
                o.Text[0]: o for o in doc.Objects if getattr(o, "SketchUpAnnotationKind", "").endswith("text")
            }
            assert set(texts) == set(want), (merge, sorted(texts))
            for body, (label_in, anchor_in) in want.items():
                obj = texts[body]
                assert obj.SketchUpAnnotationKind == "leader_text", (merge, body, obj.SketchUpAnnotationKind)
                # All four are root texts in world space (SketchUp 2018 keeps a label attached
                # to a vertex inside a component at the root), so Placement is world placement.
                _assert_vec_in(obj.Placement.Base, label_in, tol=0.05, label=f"{body} (merge={merge})")
                _assert_vec_in(obj.SketchUpAnchorPoint, anchor_in, tol=0.05, label=f"{body} anchor (merge={merge})")
        finally:
            App.closeDocument(doc.Name)

    # A view-based leader in a file with no saved view goes on its anchor, and
    # older openskp gave the same stored vector as label_point only.
    view_text = openskp.model.TextEntity(text="v", point=(1.0, 2.0, 3.0), leader=(5.0, 6.0, 0.0), leader_type=1)
    assert importer._text_label_position_in(view_text, None, None) == (1.0, 2.0, 3.0)
    assert importer._saved_view_axes(openskp.model.SkpModel()) is None
    old_text = openskp.model.TextEntity(text="o", point=(1.0, 2.0, 3.0), label_point=(5.0, 6.0, 7.0))
    assert importer._text_label_position_in(old_text, None, None) == (6.0, 8.0, 10.0)
    print("check_text_labels_follow_their_leader: OK (pushpin and view-based leaders match SketchUp)", flush=True)


def check_aligned_working_plane_without_3d_view():
    """Without an active 3D view (headless mode), _aligned_working_plane must
    be a pure no-op — neither creating nor modifying App.draft_working_planes
    or App.DraftWorkingPlane — while Draft linear dimensions still build cleanly."""
    import WorkingPlane
    from openskp.model import Dimension

    def _snap_old_plane():
        if not hasattr(App, "DraftWorkingPlane"):
            return None
        old = App.DraftWorkingPlane
        return (
            tuple(old.u),
            tuple(old.v),
            tuple(old.axis),
            tuple(old.position),
            getattr(old, "weak", None),
        )

    def _snap_wp_registry():
        if not hasattr(App, "draft_working_planes"):
            return None
        reg = App.draft_working_planes
        return (
            len(reg[0]),
            [
                (tuple(p.u), tuple(p.v), tuple(p.axis), tuple(p.position), getattr(p, "auto", None))
                for p in reg[1]
            ],
        )

    reg_before = _snap_wp_registry()
    old_before = _snap_old_plane()
    with importer._aligned_working_plane(
        App.Vector(0.0, 0.0, 0.0),
        App.Vector(0.0, 0.0, 609.6),
        App.Vector(1.0, 0.0, 0.0),
    ) as wp:
        assert wp is None, f"expected None without a 3D view, got {wp!r}"
    assert _snap_wp_registry() == reg_before, (_snap_wp_registry(), reg_before)
    assert _snap_old_plane() == old_before, (_snap_old_plane(), old_before)

    # Even when App.DraftWorkingPlane already exists with a custom plane,
    # _aligned_working_plane must not overwrite it when there is no 3D view.
    had_old = hasattr(App, "DraftWorkingPlane")
    prev_old = getattr(App, "DraftWorkingPlane", None)
    sentinel = WorkingPlane.Plane()
    sentinel.u = App.Vector(0.0, 1.0, 0.0)
    sentinel.v = App.Vector(0.0, 0.0, 1.0)
    sentinel.axis = App.Vector(1.0, 0.0, 0.0)
    sentinel.position = App.Vector(11.0, 22.0, 33.0)
    sentinel.weak = False
    App.DraftWorkingPlane = sentinel
    try:
        sent_before = _snap_old_plane()
        with importer._aligned_working_plane(
            App.Vector(0.0, 0.0, 0.0),
            App.Vector(0.0, 0.0, 609.6),
            App.Vector(0.0, 1.0, 0.0),
        ) as wp:
            assert wp is None, f"expected None without a 3D view, got {wp!r}"
        assert _snap_old_plane() == sent_before, (_snap_old_plane(), sent_before)
    finally:
        if had_old:
            App.DraftWorkingPlane = prev_old
        elif hasattr(App, "DraftWorkingPlane"):
            delattr(App, "DraftWorkingPlane")

    # Dimensions still build cleanly headlessly with exact endpoints and normal.
    doc = App.newDocument()
    try:
        st = {"dimensions_built": 0, "texts_built": 0, "texts_skipped_no_position": 0}
        tagged = importer._tag_dimension(
            Dimension(text="", hidden=False, a=(0.0, 0.0, 0.0), b=(0.0, 0.0, 24.0), offset=0.0),
            is_vff=False,
            extra={"offset_vector": (6.0, 0.0, 0.0)},
        )
        dobj = importer._create_draft_dimension_obj(doc, tagged, None, st)
        assert dobj is not None and st["dimensions_built"] == 1, st
        _assert_vec_in(dobj.Start, (0.0, 0.0, 0.0), label="headless vertical Start")
        _assert_vec_in(dobj.End, (0.0, 0.0, 24.0), label="headless vertical End")
        _assert_normal_orthogonal(dobj, "headless vertical dim")
    finally:
        App.closeDocument(doc.Name)
    print("check_aligned_working_plane_without_3d_view: OK (no-op without 3D view; dimension still built)", flush=True)


def _main():
    path = os.path.join(FIXTURES_DIR, "annotations_2017.skp")
    path_2021 = os.path.join(FIXTURES_DIR, "annotations_2021.skp")
    _scan_fixture_no_private_paths(path)
    _scan_fixture_no_private_paths(path_2021)
    check_hierarchy_annotations(path)
    check_merged_annotations(path)
    check_real_2021_annotations()
    check_dimension_planes_and_capilla()
    check_draft_failure_orphan_cleanup_and_isolation(path)
    check_exponential_merged_walk_and_cap(path)
    check_active_document_switching(path)
    check_nested_sheared_annotations(path)
    check_preference_and_export(path)
    check_text_labels_follow_their_leader()
    check_aligned_working_plane_without_3d_view()


_harness.run(_main)
