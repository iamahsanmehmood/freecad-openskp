"""Run with FreeCAD's own headless interpreter:

    freecadcmd tests/test_export_review.py

The export problems found in the Addon Index review (FreeCAD/Addons#216):
hidden shapes a boolean was made from, objects of the same name in two
documents, link arrays, and a failed export that emptied an existing file.
Positions are compared with what FreeCAD's own Part.getShape() gives."""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _harness  # noqa: E402  - freecadcmd exits 0 on a failing script; see tests/_harness.py
_harness.enable_repo_package()

try:
    from freecad.openskp_importer import exporter  # noqa: E402

    import FreeCAD as App  # noqa: E402
    import openskp  # noqa: E402
    import Part  # noqa: E402
    from FreeCAD import Placement, Rotation, Vector  # noqa: E402
except BaseException:
    _harness.die()

TURN = Rotation(Vector(0, 0, 1), 90)


def _box(doc, name, size, at=(0, 0, 0)):
    obj = doc.addObject("Part::Box", name)
    obj.Length, obj.Width, obj.Height = size
    obj.Placement = Placement(Vector(*at), Rotation())
    return obj


def _export(objects):
    path = os.path.join(tempfile.mkdtemp(), "out.skp")
    exporter.export(objects, path)
    model = openskp.SkpFile.open(path).parse()
    os.remove(path)
    os.rmdir(os.path.dirname(path))
    return model


def _parts(model):
    """The bounding box, in mm, of the faces each placed component (and the
    model itself) holds, one per tag."""
    found = []

    def bounds(points):
        return tuple(round(f(p[i] for p in points) * 25.4, 2) + 0.0 for f in (min, max) for i in range(3))

    def walk(definition, placements):
        by_tag = {}
        for face in definition.faces.values():
            for edge_id, _sign in face.loops[0]:
                edge = definition.edges[edge_id]
                for v in (definition.vertices[edge.v1_id], definition.vertices[edge.v2_id]):
                    p = (v.x, v.y, v.z)
                    for m in reversed(placements):
                        p = tuple(sum(m[r * 3 + c] * p[c] for c in range(3)) + m[9 + r] for r in range(3))
                    by_tag.setdefault(face.layer, []).append(p)
        found.extend(bounds(points) for points in by_tag.values())
        for inst in definition.instances:
            walk(model.definitions[inst.ref_idx], placements + [list(inst.matrix)])

    walk(model.root, [])
    return sorted(found)


def _in_freecad(shape):
    b = shape.BoundBox
    return tuple(round(v, 2) + 0.0 for v in (b.XMin, b.YMin, b.ZMin, b.XMax, b.YMax, b.ZMax))


def _assert_same(got, want, what):
    want = sorted(want)
    assert len(got) == len(want), f"{what}: {len(got)} parts, expected {len(want)}: {got} / {want}"
    for a, b in zip(got, want):
        assert all(abs(x - y) <= 0.02 for x, y in zip(a, b)), f"{what}: {a}, expected {b}"


def _cut_in_part(doc):
    base = _box(doc, "Base", (40, 40, 10))
    tool = _box(doc, "Tool", (10, 10, 30), (15, 15, -10))
    cut = doc.addObject("Part::Cut", "Cut")
    cut.Base, cut.Tool = base, tool
    part = doc.addObject("App::Part", "Plate")
    part.addObject(cut)
    doc.recompute()
    # FreeCAD's GUI hides what a boolean is made from; headless it stays shown.
    base.Visibility = tool.Visibility = False
    return part, cut, base, tool


def check_hidden_operands():
    doc = App.newDocument("Operands")
    try:
        part, cut, base, tool = _cut_in_part(doc)
        want = [_in_freecad(cut.Shape)]
        _assert_same(_parts(_export([part])), want, "a cut inside a part")
        link = doc.addObject("App::Link", "Link")
        link.LinkedObject = part
        link.Placement = Placement(Vector(200, 0, 0), Rotation())
        doc.recompute()
        _assert_same(_parts(_export([link])), [_in_freecad(Part.getShape(link))], "a link to that part")
        _assert_same(_parts(_export([cut, base, tool])), want, "the cut selected with its operands")
        _assert_same(_parts(_export([tool])), [_in_freecad(tool.Shape)], "a hidden object selected by itself")

        spare = _box(doc, "Spare", (5, 5, 5), (100, 0, 0))
        part.addObject(spare)
        doc.recompute()
        spare.Visibility = False
        _assert_same(_parts(_export([part])), want, "an object the user hid")
        assert exporter.last_export_stats["hidden_left_out"] == 3, exporter.last_export_stats
        spare.addProperty("App::PropertyString", "SketchUpLayer", "SketchUp", "")
        spare.SketchUpLayer = "Off"
        _assert_same(_parts(_export([part])), want + [_in_freecad(spare.Shape)], "content of a hidden SketchUp tag")
    finally:
        App.closeDocument(doc.Name)
    print("hidden operands and hidden objects: OK")


def check_same_name_in_two_documents():
    first, second = App.newDocument("First"), App.newDocument("Second")
    try:
        small, large = _box(first, "Body", (10, 10, 10)), _box(second, "Body", (50, 60, 70))
        large.Label = "Large"  # its own tag when exported by itself
        first.recompute()
        second.recompute()
        tmp = tempfile.mkdtemp()
        for doc in (first, second):  # a link into another document needs both saved
            doc.saveAs(os.path.join(tmp, doc.Name + ".FCStd"))
        links = []
        for i, target in enumerate((small, large)):
            link = first.addObject("App::Link", "Link")
            link.LinkedObject = target
            link.Placement = Placement(Vector(200 * i, 0, 0), Rotation())
            links.append(link)
        first.recompute()
        _assert_same(_parts(_export(links)), [_in_freecad(Part.getShape(o)) for o in links], "links to two documents")
        _assert_same(_parts(_export([small, large])), [_in_freecad(o.Shape) for o in (small, large)], "both selected")
    finally:
        App.closeDocument(first.Name)
        App.closeDocument(second.Name)
    print("same name in two documents: OK")


def check_link_arrays():
    doc = App.newDocument("Arrays")
    try:
        box = _box(doc, "Post", (20, 10, 30), (5, 0, 0))
        places = [Placement(Vector(0, 0, 0), Rotation()), Placement(Vector(60, 0, 0), TURN),
                  Placement(Vector(0, 80, 0), Rotation())]
        scales = [Vector(1, 1, 1), Vector(1, 1, 3), Vector(2, 1, 1)]
        for show in (True, False):
            for with_target in (True, False):
                link = doc.addObject("App::Link", "Array")
                link.LinkedObject = box
                link.LinkTransform = with_target
                link.ShowElement = show
                link.ElementCount = 3
                link.Placement = Placement(Vector(500, 0, 0), TURN)
                link.ScaleVector = Vector(1, 2, 1)
                doc.recompute()
                assert len(link.ElementList) == (3 if show else 0)
                if show:
                    for element, place, scale in zip(link.ElementList, places, scales):
                        element.Placement, element.ScaleVector = place, scale
                else:
                    link.PlacementList, link.ScaleList = places, scales
                doc.recompute()
                what = f"array, ShowElement={show}, LinkTransform={with_target}"
                want = [_in_freecad(Part.getShape(link, f"{i}.")) for i in range(3)]
                _assert_same(_parts(_export([link])), want, what)

                part = doc.addObject("App::Part", "Holder")
                part.addObject(link)
                outer = doc.addObject("App::Link", "Outer")
                outer.LinkedObject = part
                outer.Placement = Placement(Vector(0, 0, 100), Rotation())
                doc.recompute()
                moved = [(a, b, c + 100, d, e, f + 100) for a, b, c, d, e, f in want]
                _assert_same(_parts(_export([outer])), moved, what + ", inside a linked part")

                link.setElementVisible("1", False)
                _assert_same(_parts(_export([link])), [want[0], want[2]], what + ", one element hidden")

        inner = doc.addObject("App::Link", "Inner")
        inner.LinkedObject = box
        inner.Placement = Placement(Vector(0, 0, 40), Rotation())
        inner.ScaleVector = Vector(3, 1, 1)
        for with_target in (False, True):
            again = doc.addObject("App::Link", "Again")
            again.LinkedObject = inner
            again.LinkTransform = with_target
            again.Placement = Placement(Vector(0, 500, 0), Rotation())
            doc.recompute()
            _assert_same(_parts(_export([again])), [_in_freecad(Part.getShape(again))],
                         f"a link to a link, LinkTransform={with_target}")
    finally:
        App.closeDocument(doc.Name)
    print("link arrays and links to links: OK")


def check_failed_export_keeps_the_file():
    doc = App.newDocument("Keep")
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "model.skp")
    old = b"the file from yesterday"
    try:
        empty = doc.addObject("App::Part", "Empty")
        box = _box(doc, "Box", (10, 10, 10))
        doc.recompute()
        with open(path, "wb") as f:
            f.write(old)

        def fails():
            try:
                exporter.export([empty], path)
            except Exception:
                return True
            return False

        assert fails(), "an export without geometry must say so"
        with open(path, "rb") as f:
            assert f.read() == old, "a failed export changed the existing file"
        assert os.listdir(tmp) == ["model.skp"], os.listdir(tmp)

        replace = os.replace

        def full_disk(*_args):
            raise OSError("no space left")

        os.replace = full_disk
        try:
            exporter.export([box], path)
            raise AssertionError("the error must reach the user")
        except OSError:
            pass
        finally:
            os.replace = replace
        with open(path, "rb") as f:
            assert f.read() == old, "a failed write changed the existing file"
        assert os.listdir(tmp) == ["model.skp"], os.listdir(tmp)

        exporter.export([box], path)
        assert len(openskp.SkpFile.open(path).parse().root.faces) == 6
        assert os.listdir(tmp) == ["model.skp"], os.listdir(tmp)
        os.remove(path)
        exporter.export([box], path)  # no file there yet
        assert os.listdir(tmp) == ["model.skp"], os.listdir(tmp)
    finally:
        App.closeDocument(doc.Name)
    print("a failed export keeps the existing file: OK")


CHECKS = (check_hidden_operands, check_same_name_in_two_documents, check_link_arrays,
          check_failed_export_keeps_the_file)


def _main():
    for check in CHECKS:
        check()


_harness.run(_main)
