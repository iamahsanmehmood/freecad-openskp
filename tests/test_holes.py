"""Run with freecadcmd tests/test_holes.py.

Faces with holes, whichever way the hole loops wind. SketchUp writes a hole
opposite to its face's outer boundary, but a file from another writer can wind
it the same way, and Part.Face then built an invalid face that drew the hole
filled and the face around it missing. Every hole must come out as a hole.
"""
import math
import os
import sys
import tempfile
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _harness  # noqa: E402  - freecadcmd exits 0 on a failing script; see tests/_harness.py
_harness.enable_repo_package()

try:
    import FreeCAD as App  # noqa: E402
    import Part  # noqa: E402
    from freecad.openskp_importer import importer  # noqa: E402
except BaseException:
    _harness.die()

MM = 25.4
OUTER = [(0, 0, 0), (100, 0, 0), (100, 100, 0), (0, 100, 0)]  # counter-clockwise around +z
HOLE_A = [(20, 20, 0), (50, 20, 0), (50, 50, 0), (20, 50, 0)]  # counter-clockwise: same as OUTER
HOLE_B = [(60, 60, 0), (80, 60, 0), (80, 80, 0), (60, 80, 0)]


def definition_for(rings, curved=None):
    """A one-face definition. ``rings`` are point lists in mm, the first the outer
    boundary. ``curved`` maps a ring index to an arc id, making that ring's edges
    one curve."""
    curved = curved or {}
    vertices, edges, loops = {}, {}, []
    for ring_index, ring in enumerate(rings):
        ids = []
        for point in ring:
            vid = len(vertices) + 1
            vertices[vid] = SimpleNamespace(x=point[0] / MM, y=point[1] / MM, z=point[2] / MM)
            ids.append(vid)
        loop = []
        for start, end in zip(ids, ids[1:] + ids[:1]):
            eid = len(edges) + 1
            edges[eid] = SimpleNamespace(id=eid, v1_id=start, v2_id=end, curve_id=curved.get(ring_index))
            loop.append((eid, 1))
        loops.append(loop)
    face = SimpleNamespace(id=1, loops=loops, material_id=None, layer_name="")
    definition = SimpleNamespace(name="Holes", faces={1: face}, vertices=vertices, edges=edges,
                                 instances=[], arcs={})
    return definition, face


def _dist(face, point):
    return face.distToShape(Part.Vertex(App.Vector(*point)))[0]


def check_face(shape, area, hole_centres, label):
    assert shape is not None, f"{label}: no face"
    assert shape.isValid(), f"{label}: invalid face"
    assert len(shape.Faces) == 1, f"{label}: {len(shape.Faces)} faces"
    face = shape.Faces[0]
    assert len(face.Wires) == 1 + len(hole_centres), f"{label}: {len(face.Wires)} wires"
    assert math.isclose(face.Area, area, rel_tol=1e-9), f"{label}: area {face.Area}, expected {area}"
    for centre in hole_centres:
        assert _dist(face, centre) > 1.0, f"{label}: {centre} is on the face, not in a hole"
    assert _dist(face, (10, 90, 0)) < 1e-6, f"{label}: the face itself is missing"


def check_square_holes():
    for label, hole in (("same winding", HOLE_A), ("opposite winding", list(reversed(HOLE_A)))):
        definition, face = definition_for([OUTER, hole])
        stats = {}
        shape = importer._make_face_shape(definition, face, stats=stats)
        check_face(shape, 100 * 100 - 30 * 30, [(35, 35, 0)], label)
        assert stats.get("holes_reoriented", 0) == (1 if label == "same winding" else 0), (label, stats)
    # One hole each way in the same face, and the whole face wound the other way round.
    for label, rings in (("mixed", [OUTER, HOLE_A, list(reversed(HOLE_B))]),
                         ("clockwise outer", [list(reversed(OUTER)), list(reversed(HOLE_A)), HOLE_B])):
        definition, face = definition_for(rings)
        shape = importer._make_face_shape(definition, face)
        check_face(shape, 100 * 100 - 30 * 30 - 20 * 20, [(35, 35, 0), (70, 70, 0)], label)


def check_circular_hole():
    """A round hole built as a true circle (the arc path), wound like the outer boundary."""
    radius, segments = 20.0, 24
    ring = [(50 + radius * math.cos(2 * math.pi * i / segments),
             50 + radius * math.sin(2 * math.pi * i / segments), 0) for i in range(segments)]
    definition, face = definition_for([OUTER, ring], curved={1: 7})
    definition.arcs[7] = SimpleNamespace(
        center=(50 / MM, 50 / MM, 0), x_axis=(radius / MM, 0, 0), y_axis=(0, radius / MM, 0),
        is_full_circle=True, start_angle=0.0, end_angle=2 * math.pi,
    )
    stats = {}
    shape = importer._make_face_shape(definition, face, curve_edge_counts={7: segments}, stats=stats)
    check_face(shape, 100 * 100 - math.pi * radius * radius, [(50, 50, 0)], "circular hole")
    assert stats.get("face_arcs_built") == 1 and stats.get("holes_reoriented") == 1, stats
    assert any(isinstance(e.Curve, Part.Circle) for e in shape.Faces[0].Edges), "the hole is not a true circle"


def check_file_import():
    """A .skp written with holes wound like their walls imports with its openings, in
    the component hierarchy and merged."""
    import openskp

    wall = [(0, 0, 0), (100, 0, 0), (100, 0, 50), (0, 0, 50)]
    door = [(10, 0, 0.5), (30, 0, 0.5), (30, 0, 40), (10, 0, 40)]
    window = [(50, 0, 20), (80, 0, 20), (80, 0, 40), (50, 0, 40)]
    b = openskp.create()
    with b.add_component_definition("Wall") as cd:
        cd.add_face(wall, holes=[door, window])
    b.add_instance(cd, name="Wall 1")
    b.add_instance(cd, name="Wall 2", translation=(0, 200, 0))
    path = os.path.join(tempfile.mkdtemp(), "same_wound_holes.skp")
    b.save(path)
    expected = (100 * 50 - 20 * 39.5 - 30 * 20) * MM * MM
    for merge in (False, True):
        doc = App.newDocument(f"holes_{int(merge)}")
        importer.import_skp(path, doc, merge=merge)
        faces = [f for o in doc.Objects if o.TypeId.startswith("Part::") and hasattr(o, "Shape")
                 for f in o.Shape.Faces]
        assert faces, f"merge={merge}: nothing imported"
        assert all(f.isValid() for f in faces), f"merge={merge}: invalid face"
        definitions = {round(f.Area, 3) for f in faces}
        assert definitions == {round(expected, 3)}, f"merge={merge}: face areas {definitions}, expected {expected}"
        assert all(len(f.Wires) == 3 for f in faces), f"merge={merge}: {[len(f.Wires) for f in faces]}"
        App.closeDocument(doc.Name)


def _main():
    check_square_holes()
    check_circular_hole()
    check_file_import()
    print("test_holes: all checks passed")


_harness.run(_main)
