"""Run with FreeCAD's own headless interpreter:

    freecadcmd tests/test_losses.py

What an import or export can't carry over is counted and named in one warning
at the end, a file that loses nothing gives no warning, and a tag hidden in
SketchUp is written hidden again (FreeCAD/Addons#216)."""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _harness  # noqa: E402  - freecadcmd exits 0 on a failing script; see tests/_harness.py
_harness.enable_repo_package()

try:
    from _synthetic import write_synthetic  # noqa: E402
    from freecad.openskp_importer import exporter, importer  # noqa: E402

    import Draft  # noqa: E402
    import FreeCAD as App  # noqa: E402
    import openskp  # noqa: E402
    import Part  # noqa: E402
    from FreeCAD import Vector  # noqa: E402
except BaseException:
    _harness.die()

FIXTURES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
TMP = tempfile.mkdtemp()


def _warned(call):
    """Runs ``call`` and returns the console warnings it gave."""
    printed, original = [], App.Console.PrintWarning
    App.Console.PrintWarning = printed.append
    try:
        call()
    finally:
        App.Console.PrintWarning = original
    return printed


def _export(objects):
    path = os.path.join(TMP, "out.skp")
    printed = _warned(lambda: exporter.export(objects, path))
    return openskp.SkpFile.open(path).parse(), exporter.last_export_stats, printed


def _shape(doc, name, shape):
    obj = doc.addObject("Part::Feature", name)
    obj.Shape = shape
    return obj


def check_nothing_lost_is_silent():
    doc = App.newDocument("Whole")
    try:
        # The tips of a cone and a sphere give triangles without an area.
        shapes = [_shape(doc, "Box", Part.makeBox(10, 20, 30)), _shape(doc, "Ball", Part.makeSphere(10)),
                  _shape(doc, "Tip", Part.makeCone(10, 0, 20))]
        _model, stats, printed = _export(shapes)
        assert stats["faces_skipped"] == 0 and stats["warnings"] == [] and printed == [], (stats, printed)
        path = os.path.join(FIXTURES_DIR, "Test_Component.skp")
        printed = _warned(lambda: importer.import_skp(path, doc))
        assert importer.last_import_stats["warnings"] == [] and printed == [], printed
    finally:
        App.closeDocument(doc.Name)
    print("nothing lost, no warning: OK")


def check_export_names_what_it_leaves_out():
    doc = App.newDocument("Mixed")
    try:
        box = _shape(doc, "Box", Part.makeBox(10, 10, 10))
        lines = Part.makePolygon([Vector(0, 0, 0), Vector(5, 0, 0), Vector(5, 5, 0)])
        arc = Part.makeCircle(5, Vector(0, 0, 0), Vector(0, 0, 1), 0, 90)
        mixed = _shape(doc, "Mixed", Part.makeCompound([Part.makeBox(1, 1, 1), Part.makeCompound([lines, arc])]))
        mesh = doc.addObject("Mesh::Feature", "Mesh")
        text = Draft.make_text(["Note"], Vector(0, 0, 0))
        dim = Draft.make_linear_dimension(Vector(0, 0, 0), Vector(10, 0, 0), Vector(5, 5, 0))
        part = doc.addObject("App::Part", "Part")
        for obj in (box, mixed, mesh, text, dim):
            part.addObject(obj)
        doc.recompute()

        def check(objects, what):
            _model, stats, printed = _export(objects)
            got = tuple(stats[k] for k in ("loose_edges_left_out", "annotations_left_out", "meshes_left_out",
                                           "faces_skipped", "faces_written"))
            assert got == (3, 2, 1, 0, 12), (what, stats)
            want = ("out.skp: not everything was exported; left out: 3 loose line(s) or arc(s), "
                    "2 text(s) or dimension(s), 1 mesh(es) or point cloud(s)")
            assert stats["warnings"] == [want] and printed == [f"openskp export: {want}\n"], (what, printed)

        check([part], "inside a part")
        links = []
        for i in range(2):
            links.append(doc.addObject("App::Link", "Link"))
            links[-1].LinkedObject = part
            links[-1].Placement.Base = Vector(100 * i, 0, 0)
        check(links, "a component placed twice counts once")
        for obj in (box, mixed, mesh, text, dim):
            part.removeObject(obj)
        check([box, mixed, mesh, text, dim], "selected one by one")
    finally:
        App.closeDocument(doc.Name)
    print("export names what it leaves out: OK")


def check_imported_annotations_are_counted():
    path = os.path.join(FIXTURES_DIR, "annotations_2021.skp")
    for merge in (False, True):
        doc = App.newDocument("Annotated")
        try:
            printed = _warned(lambda: importer.import_skp(path, doc, merge=merge, annotations=True))
            stats = importer.last_import_stats
            want = "annotations_2021.skp: not everything was imported: skipped 1 text(s) without a 3D position"
            assert stats["warnings"] == [want] and printed == [f"openskp: {want}\n"], printed
            built = stats["texts_built"] + stats["dimensions_built"]
            assert built == 3, stats
            roots = [o for o in doc.Objects if not list(exporter._ancestors(o))]
            _model, stats, printed = _export(roots)
            assert stats["annotations_left_out"] == built and len(printed) == 1, (merge, stats)
            groups = [o for o in doc.Objects if getattr(o, "SketchUpAnnotations", False)]
            _model, stats, _printed = _export([o for g in groups for o in g.Group] + [_shape(doc, "Box", Part.makeBox(1, 1, 1))])
            assert stats["annotations_left_out"] == built, (merge, stats)
        finally:
            App.closeDocument(doc.Name)
    print("imported texts and dimensions are counted once: OK")


def _hidden_tags(model):
    return {layer.name: layer.hidden for layer in model.layers if layer.name != "Layer0"}


def check_hidden_tags_stay_hidden():
    source = os.path.join(TMP, "tags.skp")
    b = openskp.create()
    tags = {name: b.add_layer(name, hidden=hidden)
            for name, hidden in (("Off", True), ("Inner off", True), ("On", False), ("Hide only", False))}
    square = [(0, 0, 0), (10, 0, 0), (10, 10, 0), (0, 10, 0)]
    with b.add_component_definition("Leaf") as leaf:
        leaf.add_face(square)
    with b.add_component_definition("Branch") as branch:
        branch.add_instance(leaf, layer=tags["Inner off"])
        branch.add_instance(leaf, translation=(20, 0, 0), layer=tags["On"])
    b.add_instance(branch, layer=tags["On"])
    b.add_instance(leaf, translation=(0, 50, 0), layer=tags["Off"])
    b.add_instance(leaf, translation=(0, 90, 0), layer=tags["Hide only"], hidden=True)
    with open(source, "wb") as f:
        f.write(b.to_bytes())

    doc = App.newDocument("Tags")
    try:
        importer.import_skp(source, doc, merge=False)
        top = next(o for o in doc.Objects if o.Name.startswith("SketchUpModel"))
        model, stats, printed = _export([top])
        want = {"Off": True, "Inner off": True, "On": False, "Hide only": False}
        assert _hidden_tags(model) == want, _hidden_tags(model)
        assert stats["hidden_layers_written"] == 2 and printed == [], (stats, printed)
        for obj in doc.Objects:
            if getattr(obj, "SketchUpLayer", "") == "Off":
                obj.Visibility = True
        model, stats, _printed = _export([top])
        assert _hidden_tags(model) == dict(want, Off=False), "a tag shown again in FreeCAD"
    finally:
        App.closeDocument(doc.Name)

    doc = App.newDocument("Merged")
    try:
        importer.import_skp(source, doc, merge=True)
        for obj in doc.Objects:  # what the import does in the window; headless has no view to hide in
            obj.Visibility = obj.Label not in ("Off", "Inner off") and not getattr(obj, "SketchUpHidden", False)
        plain = _shape(doc, "Plain", Part.makeBox(1, 1, 1))
        plain.Visibility = False
        model, _stats, _printed = _export(doc.Objects)
        assert _hidden_tags(model) == dict(want, Plain=False), _hidden_tags(model)
    finally:
        App.closeDocument(doc.Name)
    print("tags hidden in SketchUp are written hidden: OK")


def check_single_faces_on_a_hidden_tag_are_counted():
    source = os.path.join(TMP, "face_tags.skp")
    b = openskp.create()
    off = b.add_layer("Off", hidden=True)
    for z in range(3):
        b.add_face([(0, 0, z), (10, 0, z), (10, 10, z), (0, 10, z)], layer=off if z else None, hidden=z == 2)
    with open(source, "wb") as f:
        f.write(b.to_bytes())
    for merge in (False, True):
        doc = App.newDocument("FaceTags")
        try:
            printed = _warned(lambda: importer.import_skp(source, doc, merge=merge))
            want = "openskp: face_tags.skp: not everything was imported: shows 1 face(s) that are on a hidden tag\n"
            assert printed == [want], (merge, printed)
        finally:
            App.closeDocument(doc.Name)
    print("single faces on a hidden tag are counted: OK")


def check_import_counts_filled_holes():
    source = os.path.join(TMP, "hole.skp")
    b = openskp.create()
    b.add_face([(0, 0, 0), (10, 0, 0), (10, 10, 0), (0, 10, 0)],
               holes=[[(2, 2, 0), (2, 4, 0), (4, 4, 0), (4, 2, 0)]])
    with open(source, "wb") as f:
        f.write(b.to_bytes())

    class NoHoles:
        """Part, as if FreeCAD could not build a face with a hole."""

        def __getattr__(self, name):
            return getattr(Part, name)

        def Face(self, wires):
            if len(wires) > 1:
                raise Part.OCCError("no face")
            return Part.Face(wires)

    doc = App.newDocument("Hole")
    importer.Part = NoHoles()
    try:
        printed = _warned(lambda: importer.import_skp(source, doc))
        stats = importer.last_import_stats
        assert stats["faces_holes_filled"] == 1 and stats["faces_skipped"] == 0, stats
        want = "hole.skp: not everything was imported: filled the holes of 1 face(s)"
        assert stats["warnings"] == [want] and printed == [f"openskp: {want}\n"], printed
    finally:
        importer.Part = Part
        App.closeDocument(doc.Name)
    print("filled holes are counted: OK")


def check_import_counts_faces_lost_in_copies():
    source = os.path.join(TMP, "synthetic.skp")
    write_synthetic(source)
    build = importer._make_face_shape

    def one_missing(definition, face, *args, **kwargs):
        if definition.name == "Leg" and face.id == min(definition.faces):
            return None
        return build(definition, face, *args, **kwargs)

    doc = App.newDocument("Copies")
    importer._make_face_shape = one_missing
    try:
        printed = _warned(lambda: importer.import_skp(source, doc, merge=False))
        stats = importer.last_import_stats
        # once in the component Leg, once in the sheared copy of it
        copies = [o for o in doc.Objects if o.Label.endswith("(sheared copy)")]
        assert len(copies) == 1 and len(copies[0].Shape.Faces) == 5, copies
        lost = [w for w in printed if "not everything was imported" in w]
        assert stats["faces_skipped"] == 2 + _painted_legs(doc), stats
        assert len(lost) == 1 and f"skipped {stats['faces_skipped']} face(s)" in lost[0], printed
    finally:
        importer._make_face_shape = build
        App.closeDocument(doc.Name)
    print("faces lost in sheared copies are counted: OK")


def _painted_legs(doc):
    """The definitions of Leg beyond the first, one per paint it is placed with."""
    return sum(1 for o in doc.Objects if o.TypeId == "App::Part" and o.Label.startswith("Leg (")
               and not o.Label.endswith("(sheared copy)"))


CHECKS = (check_nothing_lost_is_silent, check_export_names_what_it_leaves_out,
          check_imported_annotations_are_counted, check_hidden_tags_stay_hidden,
          check_single_faces_on_a_hidden_tag_are_counted, check_import_counts_filled_holes,
          check_import_counts_faces_lost_in_copies)


def _main():
    for check in CHECKS:
        check()


_harness.run(_main)
