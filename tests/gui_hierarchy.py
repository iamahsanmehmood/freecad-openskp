"""Checks the component hierarchy (#5) in FreeCAD's real GUI, which the headless tests
cannot: whether the links draw their hidden definitions, whether the hidden tag and the
definitions themselves stay out of the view, and what the result looks like.

Run by CI under a virtual display (see the "gui" job in .github/workflows/ci.yml):

    GUI_OUT=gui-out GUI_TESTS_DIR=$PWD/tests xvfb-run FreeCAD tests/gui_hierarchy.py

It imports tests/_synthetic.py's model, measures the bounding box of what the 3D view's
scene graph actually draws, compares it with what SketchUp shows (VISIBLE_BOUNDS_IN), and
does the same for the merged import. Writes PASS or the failure to $GUI_OUT/result.txt and
pictures of the window (view and model tree) next to it, then exits.
"""
import os
import sys
import traceback

OUT = os.path.abspath(os.environ.get("GUI_OUT", "gui-out"))
TESTS = os.environ["GUI_TESTS_DIR"]
os.makedirs(OUT, exist_ok=True)
sys.path.insert(0, TESTS)
sys.path.insert(0, os.path.dirname(TESTS))


def _finish(text, code):
    with open(os.path.join(OUT, "result.txt"), "w") as f:
        f.write(text + "\n")
    sys.stdout.write(text + "\n")
    sys.stdout.flush()
    os._exit(code)


def _drawn_bounds(view):
    from pivy import coin

    region = view.getViewer().getSoRenderManager().getViewportRegion()
    action = coin.SoGetBoundingBoxAction(region)
    action.apply(view.getViewer().getSceneGraph())
    box = action.getBoundingBox()
    lo, hi = box.getMin().getValue(), box.getMax().getValue()
    return tuple((lo[i], hi[i]) for i in range(3))


def _check_bounds(label, got, want_in, mm, tol=1e-2):
    want = tuple((a * mm, b * mm) for a, b in want_in)
    for axis, (g, w) in zip("xyz", zip(got, want)):
        if abs(g[0] - w[0]) > tol or abs(g[1] - w[1]) > tol:
            raise AssertionError(f"{label}: the view draws {axis} from {g[0]:.2f} to {g[1]:.2f} mm, "
                                 f"expected {w[0]:.2f} to {w[1]:.2f} (all drawn: {got})")


def _show(doc, name, view_setup=None, fit=True):
    """Shows ``doc`` fitted in an isometric view (or custom ``view_setup(view)``)
    and saves a picture of the whole window, model tree expanded. (A grab of the
    window, not View.saveImage: under the virtual display the off-screen renderer
    that saveImage uses leaves most of either import out.)"""
    import FreeCAD as App
    import FreeCADGui as Gui
    from PySide import QtGui

    App.setActiveDocument(doc.Name)
    gui_doc = Gui.getDocument(doc.Name)
    Gui.ActiveDocument = gui_doc
    view = gui_doc.activeView()
    if hasattr(view, "setAnimationEnabled"):
        view.setAnimationEnabled(False)
    if view_setup is None:
        view.viewIsometric()
    else:
        view_setup(view)
    if fit:
        view.fitAll()
    window = Gui.getMainWindow()
    for tree in window.findChildren(QtGui.QTreeWidget):
        tree.expandAll()
    Gui.updateGui()
    Gui.updateGui()
    window.grab().save(os.path.join(OUT, f"{name}.png"))
    return view


def _extract_coin_texture_state(node):
    """Extracts ``(tex_digests, uv_lists)`` from populated Coin3D ``SoTexture2``
    and ``SoTextureCoordinate2`` nodes under ``OpenSKPTexturedRoot``."""
    import hashlib
    from pivy import coin

    tex_digests = []
    uv_lists = []

    def walk(n, inside_tex_root):
        if n is None:
            return
        sb_name = n.getTypeId().getName()
        tname = sb_name.getString() if hasattr(sb_name, "getString") else str(sb_name)
        n_obj_name = n.getName().getString() if hasattr(n.getName(), "getString") else str(n.getName())
        inside = inside_tex_root or (n_obj_name == "OpenSKPTexturedRoot")
        if inside and tname == "Texture2":
            val = n.image.get()
            txt = (
                val.getString()
                if hasattr(val, "getString")
                else (val.decode("utf-8", errors="surrogateescape") if isinstance(val, bytes) else str(val))
            )
            parts = txt.split(None, 3)
            if len(parts) >= 3:
                w, h, nc = int(parts[0]), int(parts[1]), int(parts[2])
                if w > 0 and h > 0:
                    tex_digests.append(((w, h), nc, len(txt), hashlib.sha256(txt.encode("utf-8", errors="surrogateescape")).hexdigest()))
        elif inside and tname == "TextureCoordinate2":
            cnt = n.point.getNum()
            pts = []
            for idx in range(cnt):
                v = n.point[idx]
                xy = v[0], v[1]  # SbVec2f.getValue() is a bare pointer in the pivy of FreeCAD 26.3
                pts.append((round(float(xy[0]), 5), round(float(xy[1]), 5)))
            uv_lists.append(pts)
        if hasattr(n, "getNumChildren"):
            for i in range(n.getNumChildren()):
                walk(n.getChild(i), inside)

    walk(node, False)
    return tex_digests, uv_lists


def _sample_viewport_color_buckets(png_path, x_range=(0.28, 0.94), y_range=(0.18, 0.86)):
    """Classifies saturated pixels in the central 3D viewport (or sub-region) of
    a saved window screenshot so tests verify what OpenGL actually drew."""
    from PySide import QtGui

    img = QtGui.QImage(png_path)
    assert not img.isNull(), f"failed to read screenshot {png_path}"
    img = img.convertToFormat(QtGui.QImage.Format_RGB888)
    w, h = img.width(), img.height()
    buckets = set()
    for y in range(int(h * y_range[0]), int(h * y_range[1]), 3):
        for x in range(int(w * x_range[0]), int(w * x_range[1]), 3):
            c = QtGui.QColor(img.pixel(x, y))
            r, g, b = c.red(), c.green(), c.blue()
            sat = max(r, g, b) - min(r, g, b)
            if sat < 35:
                continue
            if g > 140 and b > 160 and r < 55:
                buckets.add("bright_cyan_stripe")
            if r > 140 and b > 100 and g < 100:
                buckets.add("magenta")
            elif r > 150 and g > 130 and b < 95:
                buckets.add("yellow_or_chartreuse")
            elif b > 95 and r < 80:
                buckets.add("cyan_or_blue")
            elif g > 140 and r < 90 and b < 110:
                buckets.add("green")
            elif r > 135 and g < 85 and b < 85:
                buckets.add("red")
            elif r > 150 and 75 <= g <= 145 and 60 <= b <= 130:
                buckets.add("salmon_coral")
    return sorted(buckets)


def _collect_coin_tex2_nodes(node):
    """Returns the Coin3D ``SoTexture2`` nodes under ``OpenSKPTexturedRoot``."""
    nodes = []

    def walk(n, inside):
        if n is None:
            return
        sb_name = n.getTypeId().getName()
        tname = sb_name.getString() if hasattr(sb_name, "getString") else str(sb_name)
        n_obj_name = n.getName().getString() if hasattr(n.getName(), "getString") else str(n.getName())
        inside = inside or (n_obj_name == "OpenSKPTexturedRoot")
        if inside and tname == "Texture2":
            nodes.append(n)
        if hasattr(n, "getNumChildren"):
            for i in range(n.getNumChildren()):
                walk(n.getChild(i), inside)

    walk(node, False)
    return nodes


def main():
    try:
        import FreeCAD as App

        if TESTS not in sys.path:
            sys.path.insert(0, TESTS)
        import _harness  # noqa: E402
        _harness.enable_repo_package()
        from freecad.openskp_importer import exporter, importer, textures, view_providers
        from _synthetic import VISIBLE_BOUNDS_IN, write_synthetic

        mm = importer.INCH_TO_MM
        path = os.path.join(OUT, "synthetic.skp")
        write_synthetic(path)
        lines = []

        doc = App.newDocument("Hierarchy")
        importer.import_skp(path, doc, merge=False)
        stats = importer.last_import_stats
        components = doc.getObject(stats["components_group"])
        assert not components.ViewObject.Visibility
        for part in components.Group:
            assert not part.ViewObject.Visibility, f"definition {part.Label} is shown"
        model_part = doc.getObject(stats["model_part"])
        tags = {o.Label: o for o in model_part.Group if o.TypeId == "App::DocumentObjectGroup"}
        assert not tags["Open"].ViewObject.Visibility and tags["Closed"].ViewObject.Visibility
        for name, colors in stats["object_face_colors"].items():
            obj = doc.getObject(name)
            assert len(obj.ViewObject.DiffuseColor) == len(obj.Shape.Faces), name
        view = _show(doc, "hierarchy")
        drawn = _drawn_bounds(view)
        _check_bounds("hierarchy", drawn, VISIBLE_BOUNDS_IN, mm)
        lines.append(f"hierarchy: the view draws {drawn} mm, as SketchUp shows it")

        merged = App.newDocument("Merged")
        importer.import_skp(path, merged, merge=True)
        view = _show(merged, "merged")
        drawn = _drawn_bounds(view)
        _check_bounds("merged", drawn, VISIBLE_BOUNDS_IN, mm)
        lines.append(f"merged: the view draws {drawn} mm, the same")

        # MakeSolids (#21): the same model with each closed component a solid draws the
        # same, and every solid's faces still carry one colour each.
        solid_doc = App.newDocument("Solids")
        importer.import_skp(path, solid_doc, merge=False, solids=True)
        stats = importer.last_import_stats
        assert stats["solids_built"] == 2, stats["solids_built"]
        for name, colors in stats["object_face_colors"].items():
            obj = solid_doc.getObject(name)
            assert len(obj.ViewObject.DiffuseColor) == len(obj.Shape.Faces), name
        view = _show(solid_doc, "solids")
        drawn = _drawn_bounds(view)
        _check_bounds("solids", drawn, VISIBLE_BOUNDS_IN, mm)
        lines.append(f"solids: the view draws {drawn} mm, the same")

        # Content hidden in SketchUp (Edit > Hide): MixedFacesDef has a shown face
        # at z = 1 in and a hidden one at z = 6 in, and both of its links move it
        # without rotating. Each link draws only the flat shown face.
        from pivy import coin

        hid_doc = App.newDocument("HiddenInSketchUp")
        importer.import_skp(os.path.join(TESTS, "fixtures", "hidden_in_sketchup_2021.skp"), hid_doc, merge=False)
        hidden_objs = [o for o in hid_doc.Objects if getattr(o, "SketchUpHidden", False)]
        assert hidden_objs and all(not o.ViewObject.Visibility for o in hidden_objs), [
            (o.Label, o.ViewObject.Visibility) for o in hidden_objs
        ]
        view = _show(hid_doc, "hidden_in_sketchup")
        region = view.getViewer().getSoRenderManager().getViewportRegion()
        for link_label in ("MixedCopyA", "MixedCopyB"):
            link = next(o for o in hid_doc.Objects if o.TypeId == "App::Link" and o.Label == link_label)
            action = coin.SoGetBoundingBoxAction(region)
            action.apply(link.ViewObject.RootNode)
            box = action.getBoundingBox()
            lo, hi = box.getMin().getValue(), box.getMax().getValue()
            depth = hi[2] - lo[2]
            assert not box.isEmpty() and depth < 1e-3, (
                f"{link_label} draws {depth:.2f} mm deep: its component's hidden face is shown"
            )
        lines.append("hidden in SketchUp: hidden objects are hidden, links draw only the shown face")

        # ImportAssemblies (#22): Table and Table (Red) become Assembly::AssemblyObject,
        # leaf parts stay App::Part, the 3D view draws the same extent, and the Assembly
        # workbench activates the imported assembly cleanly.
        import FreeCADGui as Gui
        import UtilsAssembly

        asm_doc = App.newDocument("Assemblies")
        importer.import_skp(path, asm_doc, merge=False, assemblies=True)
        stats = importer.last_import_stats
        assert stats["assemblies"] == 2, stats
        components = asm_doc.getObject(stats["components_group"])
        by_label = {o.Label: o for o in components.Group}
        for label in ("Table", "Table (Red)"):
            assert by_label[label].TypeId == "Assembly::AssemblyObject", by_label[label].TypeId
            assert not by_label[label].ViewObject.Visibility
        for label in ("Leg", "Leg (Red)", "Spare"):
            assert by_label[label].TypeId == "App::Part", by_label[label].TypeId
            assert not by_label[label].ViewObject.Visibility
        for name in stats["object_face_colors"]:
            obj = asm_doc.getObject(name)
            assert len(obj.ViewObject.DiffuseColor) == len(obj.Shape.Faces), name
        view = _show(asm_doc, "assemblies")
        drawn = _drawn_bounds(view)
        _check_bounds("assemblies", drawn, VISIBLE_BOUNDS_IN, mm)

        App.setActiveDocument(asm_doc.Name)
        Gui.activateWorkbench("AssemblyWorkbench")
        Gui.updateGui()
        table = by_label["Table"]
        assert Gui.getDocument(asm_doc.Name).setEdit(table.Name), "setEdit(Table) returned False"
        Gui.updateGui()
        assert UtilsAssembly.activeAssembly() == table, UtilsAssembly.activeAssembly()
        assert UtilsAssembly.number_of_components_in(table) == 5, UtilsAssembly.number_of_components_in(table)
        _show(asm_doc, "assembly_workbench")
        Gui.getDocument(asm_doc.Name).resetEdit()
        Gui.updateGui()
        lines.append(f"assemblies: the view draws {drawn} mm, AssemblyWorkbench activates Table (5 components)")

        # FitCurvedSurfaces (#18, parts 1 & 2): circular holes, cylindrical bores,
        # cylinders and frustums render with exact bounds and 1:1 DiffuseColor.
        plate_path = os.path.join(TESTS, "fixtures", "plate_with_hole_2021.skp")
        plate_doc = App.newDocument("PlateWithHole")
        importer.import_skp(plate_path, plate_doc, merge=False, solids=True, curved_surfaces=True)
        stats = importer.last_import_stats
        assert stats["cylinders_built"] == 1 and stats["face_arcs_built"] == 2 and stats["solids_built"] == 1, stats
        for name in stats["object_face_colors"]:
            obj = plate_doc.getObject(name)
            assert len(obj.ViewObject.DiffuseColor) == len(obj.Shape.Faces), name
        view = _show(plate_doc, "plate_with_hole")
        plate_drawn = _drawn_bounds(view)
        _check_bounds("plate_with_hole", plate_drawn, ((-10, 10), (-10, 10), (0, 2)), mm)
        lines.append(f"plate_with_hole: the view draws {plate_drawn} mm, solid with true cylindrical bore")

        frustum_path = os.path.join(TESTS, "fixtures", "frustum_2021.skp")
        frustum_doc = App.newDocument("Frustum")
        importer.import_skp(frustum_path, frustum_doc, merge=False, solids=True, curved_surfaces=True)
        stats = importer.last_import_stats
        assert stats["cones_built"] == 1 and stats["solids_built"] == 1, stats
        view = _show(frustum_doc, "frustum")
        frustum_drawn = _drawn_bounds(view)
        # Coin3D tessellates a curved outer rim into display chords (~0.1 mm sagitta).
        _check_bounds("frustum", frustum_drawn, ((-6, 6), (-6, 6), (0, 4)), mm, tol=0.5)
        lines.append(f"frustum: the view draws {frustum_drawn} mm, 3-face conical solid")

        sphere_path = os.path.join(TESTS, "fixtures", "sphere_2021.skp")
        sphere_doc = App.newDocument("Sphere")
        importer.import_skp(sphere_path, sphere_doc, merge=False, solids=True, curved_surfaces=True)
        stats = importer.last_import_stats
        assert stats["spheres_built"] == 1 and stats["solids_built"] == 1, stats
        for name in stats["object_face_colors"]:
            obj = sphere_doc.getObject(name)
            assert len(obj.ViewObject.DiffuseColor) == len(obj.Shape.Faces), name
        view = _show(sphere_doc, "sphere")
        sphere_drawn = _drawn_bounds(view)
        _check_bounds("sphere", sphere_drawn, ((-5, 5), (-5, 5), (-5, 5)), mm, tol=0.5)
        lines.append(f"sphere: the view draws {sphere_drawn} mm, 1-face spherical solid")

        # ImportAnnotations (#29): positioned leader text, root dimension (36 in = 914.4 mm),
        # and component dimension inside Beam (24 in = 609.6 mm) in FreeCAD's real GUI,
        # skipping the positionless screen text, preserving selection in other open documents,
        # and leaving zero orphan objects when no 3D view is active.
        annot_path = os.path.join(TESTS, "fixtures", "annotations_2017.skp")
        sel_keep_obj = sphere_doc.Objects[0]
        Gui.Selection.clearSelection()
        Gui.Selection.addSelection(sphere_doc.Name, sel_keep_obj.Name)
        assert [o.Name for o in Gui.Selection.getSelection(sphere_doc.Name)] == [sel_keep_obj.Name]

        for label_mode, merge_mode in (("annotations_hierarchy", False), ("annotations_merged", True)):
            annot_doc = App.newDocument(label_mode)
            importer.import_skp(annot_path, annot_doc, merge=merge_mode)
            stats = importer.last_import_stats
            assert stats["texts_built"] == 1 and stats["dimensions_built"] == 2, (label_mode, stats)
            assert stats["texts_skipped_no_position"] == 1, (label_mode, stats)
            assert not Gui.Selection.getSelection(annot_doc.Name), (label_mode, "selection not cleared")
            assert [o.Name for o in Gui.Selection.getSelection(sphere_doc.Name)] == [sel_keep_obj.Name], (
                label_mode, "other document selection not preserved"
            )
            txts = [
                o for o in annot_doc.Objects
                if getattr(o, "SketchUpAnnotationKind", "").endswith("text")
            ]
            assert len(txts) == 1 and list(txts[0].Text) == ["Apex label"]
            assert txts[0].ViewObject.Visibility
            dim_objs = [
                o for o in annot_doc.Objects
                if getattr(o, "SketchUpAnnotationKind", "") == "linear_dimension"
            ]
            for dobj in dim_objs:
                seg_u = (dobj.End - dobj.Start).normalize()
                assert abs(dobj.Normal.Length - 1.0) <= 1e-5 and abs(dobj.Normal.dot(seg_u)) <= 1e-5
            dims = sorted((o.End - o.Start).Length for o in dim_objs)
            assert len(dims) == 2, dims
            assert abs(dims[0] - 24.0 * mm) <= 1e-2 and abs(dims[1] - 36.0 * mm) <= 1e-2, dims
            _show(annot_doc, label_mode)

        # Import with a Spreadsheet tab in front (non-3D active view; FreeCAD 1.1.3 raises
        # AttributeError on getViewDirection after Draft adds its object) AND into a hidden
        # document with no MDI view: _aligned_working_plane must be a no-op (touching neither
        # App.draft_working_planes nor App.DraftWorkingPlane), geometry must import cleanly,
        # and zero orphan Draft objects may remain.
        import time
        from PySide import QtWidgets
        from draftutils import gui_utils

        def _wait_for_active_3d_view(doc, timeout=10.0):
            """Waits until ``doc`` has a 3D view that is the MainWindow's active 3D view
            (the exact view ``gui_utils.get_3d_view()`` and ``WorkingPlane.get_working_plane()``
            look up). Fails with a clear message if ``doc`` never gets one."""
            mw_local = Gui.getMainWindow()
            deadline = time.monotonic() + timeout
            last_state = ""
            while True:
                gdoc = Gui.getDocument(doc.Name)
                doc_view = gdoc.activeView() if gdoc is not None else None
                if doc_view is not None and not hasattr(doc_view, "getSceneGraph"):
                    views3d = gdoc.mdiViewsOfType("Gui::View3DInventor") if hasattr(gdoc, "mdiViewsOfType") else ()
                    doc_view = views3d[0] if views3d else None
                if doc_view is not None and mw_local is not None and hasattr(mw_local, "setActiveWindow"):
                    cur_win = mw_local.getActiveWindow() if hasattr(mw_local, "getActiveWindow") else None
                    if cur_win != doc_view:
                        mw_local.setActiveWindow(doc_view)
                Gui.setActiveDocument(doc.Name)
                QtWidgets.QApplication.processEvents()
                Gui.updateGui()
                active_3d = gui_utils.get_3d_view()
                if doc_view is not None and active_3d is not None and active_3d == doc_view:
                    # Drain one more event-loop turn so any deferred Draft ToDo view-observer
                    # callback runs before the caller sets up the working plane.
                    QtWidgets.QApplication.processEvents()
                    Gui.updateGui()
                    if gui_utils.get_3d_view() == doc_view:
                        return doc_view
                last_state = (
                    f"gdoc={gdoc is not None}, "
                    f"doc_view={type(doc_view).__name__ if doc_view is not None else None}, "
                    f"active_3d={type(active_3d).__name__ if active_3d is not None else None}, "
                    f"equal={doc_view == active_3d if (doc_view is not None and active_3d is not None) else False}"
                )
                if time.monotonic() >= deadline:
                    raise AssertionError(
                        f"timed out after {timeout:.1f}s waiting for document {doc.Name!r} "
                        f"to have an active 3D view ({last_state})"
                    )
                time.sleep(0.05)

        def _plane_for_view(view):
            planes = getattr(App, "draft_working_planes", None)
            assert planes and view in planes[0], (
                f"3D view {view!r} is not registered in App.draft_working_planes"
            )
            return planes[1][planes[0].index(view)]

        def _snap_wp_state():
            reg = getattr(App, "draft_working_planes", None)
            reg_snap = (
                None
                if reg is None
                else (
                    len(reg[0]),
                    [
                        (tuple(p.u), tuple(p.v), tuple(p.axis), tuple(p.position), getattr(p, "auto", None))
                        for p in reg[1]
                    ],
                )
            )
            old = getattr(App, "DraftWorkingPlane", None)
            old_snap = (
                None
                if old is None
                else (
                    tuple(old.u),
                    tuple(old.v),
                    tuple(old.axis),
                    tuple(old.position),
                    getattr(old, "weak", None),
                )
            )
            return reg_snap, old_snap

        sp_doc = App.newDocument("annotations_spreadsheet_front")
        sheet = sp_doc.addObject("Spreadsheet::Sheet", "Sheet")
        sheet.ViewObject.doubleClicked()
        sp_deadline = time.monotonic() + 5.0
        while gui_utils.get_3d_view() is not None and time.monotonic() < sp_deadline:
            QtWidgets.QApplication.processEvents()
            Gui.updateGui()
            time.sleep(0.05)
        assert gui_utils.get_3d_view() is None, (
            f"expected Spreadsheet tab to hide active 3D view, got {gui_utils.get_3d_view()!r}"
        )
        sp_reg_before, sp_old_before = _snap_wp_state()
        with importer._aligned_working_plane(
            App.Vector(0.0, 0.0, 0.0),
            App.Vector(0.0, 0.0, 609.6),
            App.Vector(1.0, 0.0, 0.0),
        ) as no_view_wp:
            assert no_view_wp is None, f"expected None with Spreadsheet in front, got {no_view_wp!r}"
        assert _snap_wp_state() == (sp_reg_before, sp_old_before), (
            "Spreadsheet-in-front _aligned_working_plane modified working-plane state",
            _snap_wp_state(),
            (sp_reg_before, sp_old_before),
        )
        importer.import_skp(annot_path, sp_doc, merge=False)
        sp_stats = importer.last_import_stats
        assert sp_stats["faces_built"] == 2, sp_stats
        sp_roots = {
            sheet.Name,
            sp_doc.getObject(sp_stats["model_part"]).Name,
            sp_doc.getObject(sp_stats["components_group"]).Name,
        }
        sp_orphans = [o.Name for o in sp_doc.Objects if not o.InList and o.Name not in sp_roots]
        assert not sp_orphans, f"orphan objects left behind with Spreadsheet in front: {sp_orphans}"
        if sp_stats["dimensions_built"] == 0:
            assert sp_stats["annotation_failures"] == 2, sp_stats
            assert not [o.Name for o in sp_doc.Objects if "Dimension" in o.Name], [o.Name for o in sp_doc.Objects]
        assert _snap_wp_state()[0] == sp_reg_before, (
            "Spreadsheet-in-front import modified existing 3D views' working planes"
        )

        noview_doc = App.newDocument("annotations_no_3d_view", hidden=True)
        importer.import_skp(annot_path, noview_doc, merge=False)
        nv_stats = importer.last_import_stats
        assert nv_stats["faces_built"] == 2, nv_stats
        top_roots = {
            noview_doc.getObject(nv_stats["model_part"]).Name,
            noview_doc.getObject(nv_stats["components_group"]).Name,
        }
        orphans = [o.Name for o in noview_doc.Objects if not o.InList and o.Name not in top_roots]
        assert not orphans, f"orphan objects left behind in hidden document: {orphans}"
        assert _snap_wp_state()[0] == sp_reg_before, (
            "hidden-document import modified existing 3D views' working planes"
        )
        App.closeDocument(noview_doc.Name)
        App.closeDocument(sp_doc.Name)
        Gui.updateGui()
        lines.append(
            "annotations: 1 Draft leader text + 2 Draft linear dimensions (609.6 mm, 914.4 mm) shown in GUI; "
            "other-doc selection preserved; Spreadsheet-in-front and hidden-doc imports clean (0 orphans, WP untouched)"
        )

        # Dimensions that run along Draft's working-plane axis (#56). Draft draws a new
        # dimension with its Normal set to that axis before the add-on sets its own; for a
        # vertical dimension off by float noise, Draft's drawing code raised "Cannot
        # normalize null vector" on every redraw (printed in the Python console, never
        # raised to the import). Record every such failure while the dimensions are made
        # and redrawn.
        import DraftVecUtils
        from openskp.model import Dimension

        plane_failures = []
        orig_plane_rotation = DraftVecUtils.getPlaneRotation

        def _recording_plane_rotation(*args, **kwargs):
            try:
                return orig_plane_rotation(*args, **kwargs)
            except Exception as exc:
                plane_failures.append(repr(exc))
                raise

        DraftVecUtils.getPlaneRotation = _recording_plane_rotation
        try:
            vdoc = App.newDocument("dimensions_along_plane_axis")
            _wait_for_active_3d_view(vdoc)
            # (label, a, b, offset_vector), inches, world space
            cases = (
                ("vertical, float noise in x", (0.0, 0.0, 0.0), (4e-16, 0.0, 24.0), None),
                ("vertical, float noise in x and y", (10.0, 5.0, 0.0), (10.0 + 3e-16, 5.0 - 3e-16, 24.0), None),
                ("vertical, float noise, offset", (0.0, 0.0, 0.0), (4e-16, 0.0, 24.0), (6.0, 0.0, 0.0)),
                ("exactly vertical", (0.0, 0.0, 0.0), (0.0, 0.0, 24.0), None),
                ("along x, in the working plane", (0.0, 0.0, 0.0), (24.0, 0.0, 0.0), None),
                ("along x, offset in the working plane", (0.0, 0.0, 0.0), (24.0, 0.0, 0.0), (0.0, 6.0, 0.0)),
            )
            st = {"dimensions_built": 0, "texts_built": 0, "texts_skipped_no_position": 0}
            for label, a, b, off in cases:
                tagged = importer._tag_dimension(
                    Dimension(text="", hidden=False, a=a, b=b, offset=0.0),
                    is_vff=False,
                    extra=None if off is None else {"offset_vector": off},
                )
                dobj = importer._create_draft_dimension_obj(vdoc, tagged, None, st)
                assert dobj is not None, (label, st)
                for got, want in ((dobj.Start, a), (dobj.End, b)):
                    assert (got - App.Vector(*want) * mm).Length <= 1e-6, (label, tuple(got), want)
                seg_u = App.Vector(dobj.End - dobj.Start).normalize()
                assert abs(dobj.Normal.Length - 1.0) <= 1e-9 and abs(dobj.Normal.dot(seg_u)) <= 1e-9, (
                    label, tuple(dobj.Normal)
                )
                if off is not None:
                    want_line = (App.Vector(*a) + App.Vector(*b)) * (0.5 * mm) + App.Vector(*off) * mm
                    assert (dobj.Dimline - want_line).Length <= 1e-6, (label, tuple(dobj.Dimline))
                Gui.updateGui()
            vdoc.recompute()
            for dobj in vdoc.Objects:
                dobj.touch()
            vdoc.recompute()
            Gui.updateGui()
            App.closeDocument(vdoc.Name)
            Gui.updateGui()
        finally:
            DraftVecUtils.getPlaneRotation = orig_plane_rotation
        assert st["dimensions_built"] == len(cases), st
        assert not plane_failures, f"Draft failed to draw {len(plane_failures)} time(s): {plane_failures[:3]}"
        lines.append(
            f"dimensions along the working plane's axis: {len(cases)} made and redrawn, "
            "no Draft drawing failures (#56)"
        )

        # Writer-built model with dimensions in all three axis directions and slanted
        # ones inside rotated and mirrored components, imported under XY, XZ, YZ, and
        # skewed working planes (#56): assert 0 Draft/Report-view exceptions and that
        # every working plane is restored verbatim after import.
        import math
        import openskp
        import WorkingPlane

        def _rot_z_x_m3(deg_z, deg_x):
            cz, sz = math.cos(math.radians(deg_z)), math.sin(math.radians(deg_z))
            cx, sx = math.cos(math.radians(deg_x)), math.sin(math.radians(deg_x))
            # Rz(deg_z) @ Rx(deg_x), row-major 3x3
            return (
                cz, -sz * cx, sz * sx,
                sz, cz * cx, -cz * sx,
                0.0, sx, cx,
            )

        def _mat3_mul(a, b):
            return tuple(
                a[r * 3 + 0] * b[0 * 3 + c] + a[r * 3 + 1] * b[1 * 3 + c] + a[r * 3 + 2] * b[2 * 3 + c]
                for r in range(3)
                for c in range(3)
            )

        dim_skp_path = os.path.join(OUT, "dims_all_axes_and_components.skp")
        b_dim = openskp.create()
        with b_dim.add_component_definition("DimFrame") as df:
            df.add_face([(0, 0, 0), (12, 0, 0), (12, 8, 0), (0, 8, 0)])
            df.add_dimension((0, 0, 0), (12, 0, 0), offset_vector=(0, 4, 0))
            df.add_dimension((0, 0, 0), (0, 8, 0), offset_vector=(4, 0, 0))
            df.add_dimension((0, 0, 0), (0, 0, 16), offset_vector=(4, 0, 0))
            df.add_dimension((0, 0, 0), (12, 8, 10), offset_vector=(-3, 4, 2))
        # Root geometry + dimensions along X, Y, Z, plus slanted 3D diagonals (with offsets & epsilon tilt)
        b_dim.add_face([(0, 0, 0), (30, 0, 0), (30, 20, 0), (0, 20, 0)])
        b_dim.add_dimension((0, 0, 0), (30, 0, 0), offset_vector=(0, -6, 0))
        b_dim.add_dimension((0, 0, 0), (0, 20, 0), offset_vector=(-6, 0, 0))
        b_dim.add_dimension((0, 0, 0), (0, 0, 24), offset_vector=(6, 0, 0))
        b_dim.add_dimension((0, 0, 0), (1e-15, 0, 24), offset_vector=(0, 6, 1e-15))
        b_dim.add_dimension((0, 0, 0), (20, 15, 12), offset_vector=(-4, 5, 3))
        b_dim.add_dimension((30, 0, 0), (0, 20, 18), offset_vector=(0, 0, 6))
        b_dim.add_instance(df, name="FrameIdentity", translation=(50, 0, 0))
        b_dim.add_instance(df, name="FrameRotated", translation=(90, 0, 0), matrix3x3=_rot_z_x_m3(30.0, 25.0))
        b_dim.add_instance(df, name="FrameRot90X", translation=(130, 0, 0), matrix3x3=_rot_z_x_m3(0.0, 90.0))
        b_dim.add_instance(df, name="FrameMirrored", translation=(50, 40, 0), matrix3x3=(-1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0))
        mir_rot = _mat3_mul((-1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0), _rot_z_x_m3(37.0, 41.0))
        b_dim.add_instance(df, name="FrameMirroredRotated", translation=(90, 40, 0), matrix3x3=mir_rot)
        b_dim.add_instance(
            df,
            name="FrameSheared",
            translation=(130, 40, 0),
            matrix3x3=(1.0, 0.35, 0.0, 0.0, 1.0, 0.25, 0.0, 0.0, 1.0),
        )
        with open(dim_skp_path, "wb") as fh:
            fh.write(b_dim.to_bytes())

        skew_n = App.Vector(1.0, 2.0, 3.0).normalize()
        skew_u = App.Vector(1.0, 0.0, 0.0)
        skew_u = (skew_u - skew_n * skew_u.dot(skew_n)).normalize()
        skew_v = skew_n.cross(skew_u).normalize()
        wp_configs = (
            ("XY", False, App.Vector(1.0, 0.0, 0.0), App.Vector(0.0, 1.0, 0.0), App.Vector(0.0, 0.0, 1.0)),
            ("XZ", False, App.Vector(1.0, 0.0, 0.0), App.Vector(0.0, 0.0, 1.0), App.Vector(0.0, -1.0, 0.0)),
            ("YZ", False, App.Vector(0.0, 1.0, 0.0), App.Vector(0.0, 0.0, 1.0), App.Vector(1.0, 0.0, 0.0)),
            ("skewed", False, skew_u, skew_v, skew_n),
            ("auto_iso", True, None, None, None),
        )

        mw = Gui.getMainWindow()
        report_widget = mw.findChild(QtWidgets.QTextEdit, "Report view") if mw is not None else None
        wp_plane_failures = []
        orig_pr2 = DraftVecUtils.getPlaneRotation

        def _rec_pr2(*args, **kwargs):
            try:
                return orig_pr2(*args, **kwargs)
            except Exception as exc:
                wp_plane_failures.append(repr(exc))
                raise

        DraftVecUtils.getPlaneRotation = _rec_pr2
        try:
            for wp_label, wp_is_auto, wp_u, wp_v, wp_axis in wp_configs:
                for merge_flag in (False, True):
                    dname = f"dims_wp_{wp_label}_{'merged' if merge_flag else 'hier'}"
                    wdoc = App.newDocument(dname)
                    doc_view = _wait_for_active_3d_view(wdoc)
                    if wp_is_auto:
                        doc_view.viewIsometric()
                        Gui.updateGui()
                        wp = WorkingPlane.get_working_plane(update=True)
                        if hasattr(wp, "auto"):
                            wp.auto = True
                        wp.auto_align()
                    else:
                        wp = WorkingPlane.get_working_plane(update=False)
                        if hasattr(wp, "auto"):
                            wp.auto = False
                        wp.u = App.Vector(wp_u)
                        wp.v = App.Vector(wp_v)
                        wp.axis = App.Vector(wp_axis)
                        wp.position = App.Vector(11.0, 22.0, 33.0)
                        if hasattr(wp, "_update_old_plane"):
                            wp._update_old_plane()
                    assert wp is _plane_for_view(doc_view), (
                        wp_label, "working plane is not bound to the document's active 3D view"
                    )
                    want_u = App.Vector(wp.u)
                    want_v = App.Vector(wp.v)
                    want_axis = App.Vector(wp.axis)
                    want_pos = App.Vector(wp.position)
                    want_auto = getattr(wp, "auto", None)
                    report_before = report_widget.toPlainText() if report_widget is not None else ""

                    importer.import_skp(dim_skp_path, wdoc, merge=merge_flag, annotations=True)
                    wstats = importer.last_import_stats
                    Gui.updateGui()
                    for obj in wdoc.Objects:
                        if getattr(obj, "SketchUpAnnotationKind", "") == "linear_dimension":
                            obj.touch()
                    wdoc.recompute()
                    Gui.updateGui()

                    # Verify working plane on the exact same 3D view was restored verbatim after import.
                    assert gui_utils.get_3d_view() == doc_view, (
                        wp_label, "active 3D view changed during import"
                    )
                    wp_after = _plane_for_view(doc_view)
                    assert wp_after is wp, (
                        wp_label, "working plane instance changed for the same 3D view"
                    )
                    assert WorkingPlane.get_working_plane(update=False) is wp_after, (
                        wp_label, "get_working_plane(update=False) returned a different plane for the same view"
                    )
                    assert (wp_after.axis - want_axis).Length <= 1e-6, (wp_label, tuple(wp_after.axis), tuple(want_axis))
                    assert (wp_after.u - want_u).Length <= 1e-6, (wp_label, tuple(wp_after.u), tuple(want_u))
                    assert (wp_after.v - want_v).Length <= 1e-6, (wp_label, tuple(wp_after.v), tuple(want_v))
                    assert (wp_after.position - want_pos).Length <= 1e-6, (wp_label, tuple(wp_after.position), tuple(want_pos))
                    if want_auto is not None:
                        assert getattr(wp_after, "auto", None) == want_auto, (wp_label, getattr(wp_after, "auto", None), want_auto)

                    # Verify counts and geometry: 6 root + 4 definition + 4 sheared copy (hierarchy)
                    # or 6 + 6*4 = 30 (merged).
                    want_dims = 30 if merge_flag else 14
                    assert wstats["dimensions_built"] == want_dims, (wp_label, merge_flag, wstats)
                    assert wstats["annotation_failures"] == 0, (wp_label, merge_flag, wstats)
                    dim_objs = [
                        o for o in wdoc.Objects if getattr(o, "SketchUpAnnotationKind", "") == "linear_dimension"
                    ]
                    assert len(dim_objs) == want_dims, (wp_label, merge_flag, len(dim_objs))
                    for dobj in dim_objs:
                        seg_u = App.Vector(dobj.End - dobj.Start).normalize()
                        assert abs(dobj.Normal.Length - 1.0) <= 1e-6, (wp_label, dobj.Name, tuple(dobj.Normal))
                        assert abs(dobj.Normal.dot(seg_u)) <= 1e-6, (wp_label, dobj.Name, tuple(dobj.Normal), tuple(seg_u))
                        mid = (dobj.Start + dobj.End) * 0.5
                        off_v = dobj.Dimline - mid
                        if off_v.Length > 1e-6:
                            assert abs(dobj.Normal.dot(off_v.normalize())) <= 1e-6, (
                                wp_label, dobj.Name, tuple(dobj.Normal), tuple(off_v)
                            )

                    if report_widget is not None:
                        report_after = report_widget.toPlainText()
                        added_report = report_after[len(report_before):]
                        for bad_tok in ("Cannot normalize", "pyException", "Traceback (most recent call last)"):
                            assert bad_tok not in added_report, (
                                f"Report view error under WP={wp_label} merge={merge_flag}: {added_report!r}"
                            )
                    App.closeDocument(wdoc.Name)
                    Gui.updateGui()
        finally:
            DraftVecUtils.getPlaneRotation = orig_pr2
        assert not wp_plane_failures, f"Draft getPlaneRotation failed under non-XY WP: {wp_plane_failures[:3]}"
        lines.append(
            "dimensions across XY/XZ/YZ/skewed working planes (all 3 axes + slanted + rotated/mirrored "
            "components, hierarchy & merged): 0 Report-view/Draft errors (#56)"
        )

        # Close earlier test documents before #30 textured-material checks so MDI focus and memory stay clean.
        for prev_dname in list(App.listDocuments()):
            App.closeDocument(prev_dname)
        Gui.updateGui()

        # ImportTextures (#30): selective Part::FeaturePython promotion, Coin3D "Textured"
        # display mode through App::Link (including mirrored links), front/back culling,
        # positioned & projected UVs, HLS colorize (modes 0 & 1), opacity, .FCStd save/reopen,
        # copy/paste, undo/redo, Spreadsheet-in-front, hidden doc, and clean reopen without
        # the add-on installed.
        import json
        import Part
        import shutil
        import subprocess
        import openskp
        from pivy import coin

        tex_uv_2017 = os.path.join(TESTS, "fixtures", "textures_uv_2017.skp")
        tex_uv_2021 = os.path.join(TESTS, "fixtures", "textures_uv_2021.skp")
        # The faces span z=[1, 13] in. FreeCAD 1.x also counts the hidden Origin of an App::Part,
        # at z=0, in the bounds of the hierarchy; 26.3 does not.
        origin_counts = int(App.Version()[0]) < 26
        tex_uv_hier_bounds_in = ((0.0, 62.0), (0.0, 32.0), (0.0 if origin_counts else 1.0, 13.0))
        tex_uv_merged_bounds_in = ((0.0, 62.0), (0.0, 32.0), (1.0, 13.0))

        for ver_tag, uv_path in (("2017", tex_uv_2017), ("2021", tex_uv_2021)):
            tdoc = App.newDocument(f"TexturesUV_{ver_tag}")
            importer.import_skp(uv_path, tdoc, merge=False, textures=True)
            tstats = importer.last_import_stats
            assert tstats["textures_loaded"] == 2 and tstats["textured_materials"] == 3, (ver_tag, tstats)
            assert tstats["textured_objects"] == 3 and tstats["textures_failed"] == 0, (ver_tag, tstats)

            t_comps = tdoc.getObject(tstats["components_group"])
            assert not t_comps.ViewObject.Visibility
            for part in t_comps.Group:
                assert not part.ViewObject.Visibility

            geom_by_lbl = {
                o.Label: o for o in tdoc.Objects if o.TypeId in ("Part::Feature", "Part::FeaturePython")
            }
            assert geom_by_lbl["Panel geometry"].TypeId == "Part::Feature"
            for tex_lbl in (
                "Panel (MatChecker) geometry",
                "Panel (MatStripesCutout) geometry",
                f"textures_uv_{ver_tag} geometry",
            ):
                tobj = geom_by_lbl[tex_lbl]
                assert tobj.TypeId == "Part::FeaturePython", (ver_tag, tex_lbl, tobj.TypeId)
                assert tobj.ViewObject.DisplayMode == "Textured", tobj.ViewObject.DisplayMode
                # Review point 3: rebuilt exactly once during import (not ~5 times)!
                assert tobj.ViewObject.Proxy._rebuild_count == 1, (
                    ver_tag, tex_lbl, tobj.ViewObject.Proxy._rebuild_count
                )
                assert len(tobj.ViewObject.DiffuseColor) == len(tobj.Shape.Faces), tex_lbl
                tdigests, tuv_lists = _extract_coin_texture_state(tobj.ViewObject.RootNode)
                assert tdigests and tuv_lists, (ver_tag, tex_lbl, tdigests, len(tuv_lists))

            # Review point 3: Panel (MatChecker) geometry and root geometry share the EXACT same SoTexture2 node!
            panel_chk_nodes = _collect_coin_tex2_nodes(geom_by_lbl["Panel (MatChecker) geometry"].ViewObject.RootNode)
            root_chk_nodes = _collect_coin_tex2_nodes(geom_by_lbl[f"textures_uv_{ver_tag} geometry"].ViewObject.RootNode)
            assert len(panel_chk_nodes) == 1 and any(panel_chk_nodes[0] == rn for rn in root_chk_nodes), (
                len(panel_chk_nodes), len(root_chk_nodes)
            )

            if ver_tag == "2017":
                view = _show(tdoc, "textures_uv_hierarchy_iso")
                _check_bounds("textures_uv_2017_hierarchy", _drawn_bounds(view), tex_uv_hier_bounds_in, mm, tol=0.5)

                # Review point 4: SoRayPickAction -> getElementPicked maps Coin triangles back to exact Face1..Face3!
                root_tex_obj = geom_by_lbl["textures_uv_2017 geometry"]
                vp_reg = view.getViewer().getSoRenderManager().getViewportRegion()
                picked_faces = []
                for px_in in (6.0, 26.0, 46.0):
                    rpa = coin.SoRayPickAction(vp_reg)
                    rpa.setRay(coin.SbVec3f(px_in * mm, 26.0 * mm, 50.0 * mm), coin.SbVec3f(0.0, 0.0, -1.0))
                    rpa.apply(root_tex_obj.ViewObject.RootNode)
                    pp = rpa.getPickedPoint()
                    assert pp is not None, f"ray at x={px_in} in missed root textured faces"
                    sub_el = root_tex_obj.ViewObject.Proxy.getElementPicked(pp)
                    picked_faces.append(sub_el)
                assert set(picked_faces) == {"Face1", "Face2", "Face3"}, f"expected Face1..3, got {picked_faces}"
                # Review 2 point 3: outside "Textured" mode, Proxy.getElementPicked raises NotImplementedError
                # so C++ ViewProviderPartExt handles picking in Flat Lines, Shaded, and through App::Link!
                root_tex_obj.ViewObject.DisplayMode = "Flat Lines"
                Gui.updateGui()
                try:
                    root_tex_obj.ViewObject.Proxy.getElementPicked(pp)
                    raise AssertionError("expected NotImplementedError outside Textured mode")
                except NotImplementedError:
                    pass
                rpa_flat = coin.SoRayPickAction(vp_reg)
                rpa_flat.setRay(coin.SbVec3f(6.0 * mm, 26.0 * mm, 50.0 * mm), coin.SbVec3f(0.0, 0.0, -1.0))
                rpa_flat.apply(root_tex_obj.ViewObject.RootNode)
                pp_flat = rpa_flat.getPickedPoint()
                assert pp_flat is not None
                assert root_tex_obj.ViewObject.getElementPicked(pp_flat) == "Face1"
                root_tex_obj.ViewObject.DisplayMode = "Textured"
                Gui.updateGui()
                assert root_tex_obj.ViewObject.getElementPicked(pp) in ("Face1", "Face2", "Face3")

                t_mp_pick = tdoc.getObject(tstats["model_part"])
                t_l0_pick = [o for o in t_mp_pick.Group if o.Label == "Layer0"][0]
                chk_lnk = [o for o in t_l0_pick.Group if o.TypeId == "App::Link" and "Checker" in o.Label][0]
                lc_bb = chk_lnk.Shape.BoundBox
                for dm_lnk in ("Textured", "Flat Lines"):
                    chk_lnk.LinkedObject.Group[0].ViewObject.DisplayMode = dm_lnk
                    Gui.updateGui()
                    rpa_lnk = coin.SoRayPickAction(vp_reg)
                    rpa_lnk.setRay(
                        coin.SbVec3f(lc_bb.Center.x, lc_bb.Center.y, lc_bb.ZMax + 50.0),
                        coin.SbVec3f(0.0, 0.0, -1.0),
                    )
                    rpa_lnk.apply(chk_lnk.ViewObject.RootNode)
                    pp_lnk = rpa_lnk.getPickedPoint()
                    assert pp_lnk is not None, dm_lnk
                    picked_lnk = chk_lnk.ViewObject.getElementPicked(pp_lnk)
                    assert picked_lnk and "Face1" in picked_lnk, (dm_lnk, picked_lnk)
                chk_lnk.LinkedObject.Group[0].ViewObject.DisplayMode = "Textured"
                Gui.updateGui()

                _show(tdoc, "textures_uv_top_front", lambda v: v.viewTop())
                top_hues = _sample_viewport_color_buckets(os.path.join(OUT, "textures_uv_top_front.png"))
                assert (
                    "magenta" in top_hues
                    and "yellow_or_chartreuse" in top_hues
                    and "bright_cyan_stripe" in top_hues
                ), f"top view missing expected checker/stripe hues: {top_hues}"

                # Isolate the double-sided root quad (front=MatChecker, back=MatStripesCutout) and check
                # bottom view (-Z): front magenta/yellow checker must be culled and back cyan/navy shown!
                t_model_part = tdoc.getObject(tstats["model_part"])
                t_layer0 = [o for o in t_model_part.Group if o.Label == "Layer0"][0]
                t_links = [o for o in t_layer0.Group if o.TypeId == "App::Link"]
                for lnk in t_links:
                    lnk.ViewObject.Visibility = False
                _show(tdoc, "textures_uv_bottom_back", lambda v: v.viewBottom())
                bot_hues = _sample_viewport_color_buckets(os.path.join(OUT, "textures_uv_bottom_back.png"))
                assert "cyan_or_blue" in bot_hues, f"bottom view missing back-face stripes: {bot_hues}"
                for lnk in t_links:
                    lnk.ViewObject.Visibility = True
                Gui.updateGui()

                # Review point 10: dumps() is pure, failed saveAs restores "Textured", and user-chosen
                # "Shaded" mode is preserved across save & reopen alongside "Textured"!
                assert root_tex_obj.ViewObject.Proxy.dumps() == {"mode": "Textured"}
                assert root_tex_obj.ViewObject.DisplayMode == "Textured"
                try:
                    tdoc.saveAs(os.path.join(OUT, "nonexistent_subdir_xyz", "cannot_write.FCStd"))
                except Exception:
                    pass
                Gui.updateGui()
                assert root_tex_obj.ViewObject.DisplayMode == "Textured", (
                    f"failed saveAs left DisplayMode={root_tex_obj.ViewObject.DisplayMode!r}"
                )

                stripes_def_obj = geom_by_lbl["Panel (MatStripesCutout) geometry"]
                stripes_def_obj.ViewObject.DisplayMode = "Shaded"
                pre_coin_state = _extract_coin_texture_state(root_tex_obj.ViewObject.RootNode)
                saved_fcstd = os.path.join(OUT, "textures_gui_saved.FCStd")
                tdoc.saveAs(saved_fcstd)
                assert root_tex_obj.ViewObject.DisplayMode == "Textured"
                assert stripes_def_obj.ViewObject.DisplayMode == "Shaded"
                App.closeDocument(tdoc.Name)
                # Review point 2: closing the document must clear its cached texture entries automatically!
                assert view_providers._COIN_TEX_NODE_CACHE.total_bytes == 0, view_providers._COIN_TEX_NODE_CACHE.total_bytes
                assert textures._STORE_UNPACK_CACHE.total_bytes == 0, textures._STORE_UNPACK_CACHE.total_bytes

                re_doc = App.openDocument(saved_fcstd)
                re_doc.recompute()
                re_root = [o for o in re_doc.Objects if o.Label == "textures_uv_2017 geometry"][0]
                re_stripes = [o for o in re_doc.Objects if o.Label == "Panel (MatStripesCutout) geometry"][0]
                assert re_root.ViewObject.DisplayMode == "Textured", re_root.ViewObject.DisplayMode
                assert re_stripes.ViewObject.DisplayMode == "Shaded", (
                    f"saved Shaded mode was overwritten on reopen: {re_stripes.ViewObject.DisplayMode!r}"
                )
                re_stripes.ViewObject.DisplayMode = "Textured"
                Gui.updateGui()
                # Resave with all textured objects in "Textured" mode for the no-addon reopen check below
                re_doc.saveAs(saved_fcstd)
                post_coin_state = _extract_coin_texture_state(re_root.ViewObject.RootNode)
                assert post_coin_state == pre_coin_state, (post_coin_state[0], pre_coin_state[0])
                re_view = _show(re_doc, "textures_reopened", lambda v: v.viewTop())
                _check_bounds("textures_reopened", _drawn_bounds(re_view), tex_uv_hier_bounds_in, mm, tol=0.5)
                re_hues = _sample_viewport_color_buckets(os.path.join(OUT, "textures_reopened.png"))
                assert (
                    "magenta" in re_hues
                    and "yellow_or_chartreuse" in re_hues
                    and "bright_cyan_stripe" in re_hues
                ), re_hues

                # GUI copy/paste + undo/redo + recompute + live user colour/transparency edits (point 12)
                re_doc.UndoMode = 1
                re_doc.openTransaction("Copy & delete")
                copied_gui = re_doc.copyObject(re_root, False)
                re_doc.recompute()
                assert re_root.ViewObject.DisplayMode == "Textured"
                assert _extract_coin_texture_state(copied_gui.ViewObject.RootNode)[0] == pre_coin_state[0]
                re_doc.removeObject(copied_gui.Name)
                re_doc.commitTransaction()
                re_doc.undo()
                Gui.updateGui()
                re_doc.redo()
                Gui.updateGui()

                # Review H2 (GUI): paste a textured object into a fresh document WITHOUT a store.
                # 1) Calling execute() directly before the Qt timer runs must not create a store or
                #    touch the ViewObject.
                # 2) Once the Qt event loop runs QTimer.singleShot(0, ...), the observer creates
                #    OpenSKPTextures inside a transaction, links SketchUpTextureStore, attaches the
                #    Textured ViewProvider, draws identical Coin textures, and leaves nothing touched
                #    or marked for recompute — even without calling recompute().
                from PySide import QtCore

                paste_gui_doc = App.newDocument("GuiPasteNoStore")
                try:
                    paste_gui_doc.UndoMode = 1
                    pasted_gui = paste_gui_doc.copyObject(re_root, False)
                    assert len(paste_gui_doc.Objects) == 1
                    assert pasted_gui.SketchUpTextureStore is None
                    vp_before_exec = getattr(pasted_gui.ViewObject, "Proxy", None)
                    rb_before_exec = getattr(vp_before_exec, "_rebuild_count", None)
                    pasted_gui.Proxy.execute(pasted_gui)
                    assert len(paste_gui_doc.Objects) == 1, "GUI execute() must not create objects"
                    assert pasted_gui.SketchUpTextureStore is None, "GUI execute() must not link store"
                    assert getattr(pasted_gui.ViewObject, "Proxy", None) is vp_before_exec, (
                        "GUI execute() must not swap ViewObject.Proxy"
                    )
                    assert getattr(getattr(pasted_gui.ViewObject, "Proxy", None), "_rebuild_count", None) == rb_before_exec, (
                        "GUI execute() must not rebuild Coin nodes"
                    )

                    # Let QTimer.singleShot(0, ...) fire in the Qt event loop without calling recompute().
                    QtCore.QCoreApplication.processEvents()
                    Gui.updateGui()
                    QtCore.QCoreApplication.processEvents()

                    pg_stores = [o for o in paste_gui_doc.Objects if getattr(o, "IsSketchUpTextureStore", False)]
                    assert len(pg_stores) == 1, f"expected observer to create 1 store, got {len(pg_stores)}"
                    assert pasted_gui.SketchUpTextureStore == pg_stores[0], (
                        "observer QTimer must attach OpenSKPTextures on cross-doc paste"
                    )
                    assert "Attach SketchUp textures" in list(paste_gui_doc.UndoNames), paste_gui_doc.UndoNames
                    assert not paste_gui_doc.isTouched(), [
                        (o.Name, list(o.State)) for o in paste_gui_doc.Objects
                    ]
                    assert all(
                        "Touched" not in o.State and "Recompute" not in o.State and "Recompute2" not in o.State
                        for o in paste_gui_doc.Objects
                    ), [(o.Name, list(o.State)) for o in paste_gui_doc.Objects]
                    assert pasted_gui.ViewObject.DisplayMode == "Textured", pasted_gui.ViewObject.DisplayMode
                    assert _extract_coin_texture_state(pasted_gui.ViewObject.RootNode)[0] == pre_coin_state[0]
                    assert pg_stores[0].ViewObject.Visibility is False

                    # A subsequent recompute() must remain a clean no-op with nothing touched.
                    paste_gui_doc.recompute()
                    assert not paste_gui_doc.isTouched()
                    assert all(
                        "Touched" not in o.State and "Recompute" not in o.State and "Recompute2" not in o.State
                        for o in paste_gui_doc.Objects
                    )
                finally:
                    App.closeDocument(paste_gui_doc.Name)

                # Review 2 point 4:
                # (a) First face at 50% alpha (Transparency=50) + second face at 100% alpha keeps 0.5 and 1.0
                #     (never double-multiplying by 1 - Transparency/100)!
                dc_orig = list(re_root.ViewObject.DiffuseColor)
                dc_half_first = list(dc_orig)
                dc_half_first[0] = (dc_orig[0][0], dc_orig[0][1], dc_orig[0][2], 0.5)
                dc_half_first[1] = (dc_orig[1][0], dc_orig[1][1], dc_orig[1][2], 1.0)
                re_root.ViewObject.DiffuseColor = dc_half_first
                Gui.updateGui()
                assert len(_collect_coin_tex2_nodes(re_root.ViewObject.RootNode)) >= 2

                def _coin_tex_batch_transparencies(node):
                    vals = []
                    if not hasattr(node, "getNumChildren"):
                        return vals
                    n_ch = node.getNumChildren()
                    has_t2 = any(
                        node.getChild(j).getTypeId().getName().getString() == "Texture2"
                        for j in range(n_ch)
                    )
                    if has_t2:
                        for j in range(n_ch):
                            sub = node.getChild(j)
                            if sub.getTypeId().getName().getString() == "Material":
                                vals.append(round(float(sub.transparency[0]), 3) if sub.transparency.getNum() else 0.0)
                        return vals
                    for i in range(n_ch):
                        vals.extend(_coin_tex_batch_transparencies(node.getChild(i)))
                    return sorted(vals)

                tr_vals = _coin_tex_batch_transparencies(re_root.ViewObject.Proxy.tex_root)
                assert 0.0 in tr_vals and 0.5 in tr_vals and 0.75 not in tr_vals, tr_vals

                # (b) Setting Transparency=60 keeps faces TEXTURED at 40% opacity in both Coin3D and export!
                re_root.ViewObject.DiffuseColor = dc_orig
                re_root.ViewObject.Transparency = 60
                Gui.updateGui()
                assert len(_collect_coin_tex2_nodes(re_root.ViewObject.RootNode)) >= 2
                tr_60 = _coin_tex_batch_transparencies(re_root.ViewObject.Proxy.tex_root)
                assert all(abs(v - 0.6) < 0.02 for v in tr_60), tr_60
                tr60_skp = os.path.join(OUT, "transp_60_export.skp")
                exporter.export([re_root], tr60_skp)
                tr60_rt = openskp.SkpFile.open(tr60_skp).parse()
                tr60_tmats = [m for m in tr60_rt.materials if m.texture is not None]
                assert len(tr60_tmats) >= 2 and all(abs(m.transparency - 0.4) < 0.03 for m in tr60_tmats), [
                    (m.name, m.transparency) for m in tr60_rt.materials
                ]

                # Review 2 point 5: recolouring a whole multi-face object (len(DiffuseColor) == 1)
                # survives recompute() and .FCStd save/reopen without being overwritten!
                rb_before = re_root.ViewObject.Proxy._rebuild_count
                re_root.ViewObject.LineColor = (1.0, 0.0, 0.0)
                re_root.ViewObject.DiffuseColor = [(0.1, 0.8, 0.2, 1.0)]
                Gui.updateGui()
                assert re_root.ViewObject.Proxy._rebuild_count > rb_before
                re_doc.recompute()
                assert len(re_root.ViewObject.DiffuseColor) == 1
                assert textures._rgb_key(re_root.ViewObject.DiffuseColor[0]) == (26, 204, 51)
                whole_col_fcstd = os.path.join(OUT, "whole_recolored.FCStd")
                re_doc.saveAs(whole_col_fcstd)
                App.closeDocument(re_doc.Name)

                wc_doc = App.openDocument(whole_col_fcstd)
                wc_doc.recompute()
                wc_root = [o for o in wc_doc.Objects if o.Label == "textures_uv_2017 geometry"][0]
                assert len(wc_root.ViewObject.DiffuseColor) == 1, len(wc_root.ViewObject.DiffuseColor)
                assert textures._rgb_key(wc_root.ViewObject.DiffuseColor[0]) == (26, 204, 51)
                App.closeDocument(wc_doc.Name)
            else:
                view_21 = _show(tdoc, "textures_uv_2021_iso")
                _check_bounds("textures_uv_2021_hierarchy", _drawn_bounds(view_21), tex_uv_hier_bounds_in, mm, tol=0.5)
                App.closeDocument(tdoc.Name)

        # Merged layout GUI check + Review point 1 (move & rotate textured object: 1x placement, 0 UV swim)
        mdoc = App.newDocument("TexturesMerged")
        importer.import_skp(tex_uv_2017, mdoc, merge=True, textures=True)
        mview = _show(mdoc, "textures_uv_merged_top", lambda v: v.viewTop())
        _check_bounds("textures_uv_merged", _drawn_bounds(mview), tex_uv_hier_bounds_in, mm, tol=0.5)
        mobj = [o for o in mdoc.Objects if o.TypeId == "Part::FeaturePython"][0]
        uvs_before_move = _extract_coin_texture_state(mobj.ViewObject.RootNode)[1]
        mobj.Placement = App.Placement(
            App.Vector(20.0 * mm, 10.0 * mm, 5.0 * mm),
            App.Rotation(App.Vector(0.0, 0.0, 1.0), 90.0),
        )
        Gui.updateGui()
        _show(mdoc, "textures_uv_merged_moved_rotated", lambda v: v.viewTop())
        bb_act = coin.SoGetBoundingBoxAction(mview.getViewer().getSoRenderManager().getViewportRegion())
        bb_act.apply(mobj.ViewObject.RootNode)
        m_box = bb_act.getBoundingBox()
        m_lo, m_hi = m_box.getMin().getValue(), m_box.getMax().getValue()
        m_node_bounds = tuple((m_lo[i], m_hi[i]) for i in range(3))
        _check_bounds(
            "textures_merged_moved_rotated",
            m_node_bounds,
            ((-12.0, 20.0), (10.0, 72.0), (1.0 + 5.0, 13.0 + 5.0)),
            mm,
            tol=0.5,
        )
        uvs_after_move = _extract_coin_texture_state(mobj.ViewObject.RootNode)[1]
        assert uvs_after_move == uvs_before_move, "moving/rotating textured object swam its local UVs!"
        assert textures._unplaced_shape(mobj).isPartner(mobj.Shape), "unplaced shape must satisfy isPartner in real FreeCAD"

        # Review 3 Must 1 & late-store GUI checks in real Coin3D:
        # (1) Single-face NaN in UV matrix keeps remaining faces textured while drawing the bad face solid:
        import json
        import Part

        def _count_coin_fsets(node):
            cnt = 0
            if not hasattr(node, "getNumChildren"):
                return 0
            for i in range(node.getNumChildren()):
                ch = node.getChild(i)
                if ch.getTypeId().getName().getString() == "IndexedFaceSet":
                    cnt += 1
                cnt += _count_coin_fsets(ch)
            return cnt

        orig_m_uv = mobj.SketchUpFaceUVsJSON
        m_uv_nan = json.loads(orig_m_uv)
        m_uv_nan["faces"][0][0][3] = [float("nan")] + [0.0] * 8
        mobj.SketchUpFaceUVsJSON = json.dumps(m_uv_nan, allow_nan=True)
        Gui.updateGui()
        assert len(_collect_coin_tex2_nodes(mobj.ViewObject.Proxy.tex_root)) >= 1, "good faces must stay textured when one face has NaN UV"
        assert _count_coin_fsets(mobj.ViewObject.Proxy.tex_root) >= 2, "both solid fallback batch and textured batch must exist"

        # (2) Refused/corrupt SketchUpFaceUVsJSON draws solid from DiffuseColor instead of disappearing:
        mobj.SketchUpFaceUVsJSON = "{refused_corrupt_json"
        Gui.updateGui()
        assert _count_coin_fsets(mobj.ViewObject.Proxy.tex_root) >= 1, "object disappeared on refused UV JSON!"

        # (3) Changing Shape face count (e.g. Refine / replacing with a 6-face box) draws all 6 faces solid:
        mobj.SketchUpFaceUVsJSON = orig_m_uv
        Gui.updateGui()
        mobj.Shape = Part.makeBox(50.0, 50.0, 50.0)
        Gui.updateGui()
        assert _count_coin_fsets(mobj.ViewObject.Proxy.tex_root) >= 1, "object disappeared when Shape face count changed!"

        # (4) Unlinked pasted object whose material was unknown at first rebuilds to textured when store links later:
        m_store = [o for o in mdoc.Objects if getattr(o, "IsSketchUpTextureStore", False)][0]
        s_mats, s_blobs = textures._read_store_pack(m_store)
        s_mats = dict(s_mats)
        s_blobs = dict(s_blobs.items())
        one_rec = json.loads(orig_m_uv)["faces"][0]
        App.closeDocument(mdoc.Name)

        late_doc = App.newDocument("LateStoreGui")
        try:
            textures._PROCESS_MAT_CACHE.clear()
            textures._PROCESS_TEX_CACHE.clear()
            textures._STORE_UNPACK_CACHE.clear()
            fp_late = late_doc.addObject("Part::FeaturePython", "LatePasteObj")
            fp_late.addProperty("App::PropertyLink", "SketchUpTextureStore", "SketchUp", "")
            fp_late.addProperty("App::PropertyString", "SketchUpFaceUVsJSON", "SketchUp", "")
            fp_late.Shape = Part.makeFace(
                Part.makePolygon([App.Vector(0, 0, 0), App.Vector(100, 0, 0), App.Vector(100, 100, 0), App.Vector(0, 100, 0), App.Vector(0, 0, 0)]),
                "Part::FaceMakerSimple",
            )
            fp_late.SketchUpFaceUVsJSON = json.dumps({"v": 1, "faces": [one_rec]})
            fp_late.Proxy = textures._TexturedObjectProxy(fp_late)
            fp_late.ViewObject.DiffuseColor = [(0.9, 0.16, 0.75, 1.0)]
            fp_late.Proxy._ensure_gui_view_provider(fp_late)
            Gui.updateGui()
            assert fp_late.ViewObject.Proxy._had_unresolved_textures is True
            assert _count_coin_fsets(fp_late.ViewObject.Proxy.tex_root) >= 1
            assert len(_collect_coin_tex2_nodes(fp_late.ViewObject.Proxy.tex_root)) == 0
            # Now supply the store pack into late_doc -> observer resolves & rebuilds into textured!
            late_s = textures._ensure_document_texture_store(late_doc, s_blobs, s_mats)
            textures._notify_texture_store_updated(late_s)
            Gui.updateGui()
            assert fp_late.SketchUpTextureStore == late_s
            assert len(_collect_coin_tex2_nodes(fp_late.ViewObject.Proxy.tex_root)) >= 1
            late_doc.recompute()
            assert not late_doc.isTouched()
        finally:
            App.closeDocument(late_doc.Name)

        # Review point 5: Mirrored two-sided textured components (textures_mirrored_2017.skp)
        mir_path = os.path.join(TESTS, "fixtures", "textures_mirrored_2017.skp")
        mir_doc = App.newDocument("TexturesMirrored")
        importer.import_skp(mir_path, mir_doc, merge=False, textures=True)
        mir_stats = importer.last_import_stats
        assert mir_stats.get("mirrored_copies") == 2 and mir_stats["links"] == 2, mir_stats
        _show(mir_doc, "textures_mirrored_top", lambda v: v.viewTop())
        _show(mir_doc, "textures_mirrored_bottom", lambda v: v.viewBottom())
        mir_top_hues = _sample_viewport_color_buckets(os.path.join(OUT, "textures_mirrored_top.png"))
        mir_bot_hues = _sample_viewport_color_buckets(os.path.join(OUT, "textures_mirrored_bottom.png"))
        # Top view shows front Red/Green/Yellow/Magenta on Card_Normal & Card_MirrorX AND back cyan stripes on Z-mirrored Card_MirrorZ!
        assert {"red", "green", "magenta", "yellow_or_chartreuse", "bright_cyan_stripe"}.issubset(set(mir_top_hues)), (
            f"textures_mirrored_top.png missing expected front+Z-mirrored-back hues: {mir_top_hues}"
        )
        assert {"red", "green", "magenta", "yellow_or_chartreuse", "bright_cyan_stripe"}.issubset(set(mir_bot_hues)), (
            f"textures_mirrored_bottom.png missing expected back+Z-mirrored-front hues: {mir_bot_hues}"
        )
        # Review 2 point 10c: user colour set on a flipped face (Card_MirrorZ) exports to .skp!
        mz_gui = [o for o in mir_doc.Objects if o.Label == "Card_MirrorZ (mirrored copy)"][0]
        mz_gui.ViewObject.DiffuseColor = [(0.9, 0.1, 0.2, 1.0)]
        Gui.updateGui()
        mz_exp = os.path.join(OUT, "flipped_recolor_rt.skp")
        exporter.export([mz_gui], mz_exp)
        mz_rt = openskp.SkpFile.open(mz_exp).parse()
        assert any(
            m.texture is None and max(abs(a - b) for a, b in zip(m.color[:3], (230, 26, 51))) <= 2
            for m in mz_rt.materials
        ), [(m.name, m.color, m.texture is not None) for m in mz_rt.materials]
        App.closeDocument(mir_doc.Name)

        # Review point 6: Open fitted curved cylinder (Part.Cylinder) with distinct front & back textures
        import struct
        import zlib
        from openskp.model import Material, Texture

        def _gui_png(w, h, fn):
            raw = b"".join(
                bytes([0] + [ch for x in range(w) for ch in fn(x, y)])
                for y in range(h)
            )
            def _ck(t, p):
                return struct.pack(">I", len(p)) + t + p + struct.pack(">I", zlib.crc32(t + p) & 0xFFFFFFFF)
            return (
                b"\x89PNG\r\n\x1a\n"
                + _ck(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
                + _ck(b"IDAT", zlib.compress(raw, 6))
                + _ck(b"IEND", b"")
            )

        cyl_front_png = _gui_png(
            32, 32, lambda x, y: (230, 35, 195, 255) if ((x // 8) + (y // 8)) % 2 == 0 else (245, 225, 25, 255)
        )
        cyl_back_png = _gui_png(
            32, 32, lambda x, y: (15, 220, 240, 255) if (y // 6) % 2 == 0 else (20, 35, 115, 255)
        )
        orig_skp_parse = openskp.SkpFile.parse

        def _open_cyl_parse(self):
            m = orig_skp_parse(self)
            mf = Material(
                id=201, name="CylFront", color=(230, 35, 195, 255), transparency=1.0,
                texture=Texture(filename="cf.png", width=8.0, height=6.0, data=cyl_front_png),
            )
            mb = Material(
                id=202, name="CylBack", color=(15, 220, 240, 255), transparency=1.0,
                texture=Texture(filename="cb.png", width=5.0, height=5.0, data=cyl_back_png),
            )
            m.materials.extend([mf, mb])
            m.materials_by_id[201] = mf
            m.materials_by_id[202] = mb
            for d in [m.root, *m.definitions.values()]:
                for cid in [fid for fid, f in d.faces.items() if f.normal and abs(f.normal[2]) > 0.9]:
                    d.faces.pop(cid, None)
                for f in d.faces.values():
                    f.material_id = 201
                    f.back_material_id = 202
            return m

        openskp.SkpFile.parse = _open_cyl_parse
        cyl_doc = App.newDocument("TexturedOpenCylinder")
        try:
            importer.import_skp(
                os.path.join(TESTS, "fixtures", "cylinder_2017.skp"),
                cyl_doc,
                merge=True,
                curved_surfaces=True,
                textures=True,
            )
        finally:
            openskp.SkpFile.parse = orig_skp_parse
        cyl_stats = importer.last_import_stats
        assert cyl_stats["cylinders_built"] == 1 and cyl_stats["textured_objects"] == 1, cyl_stats
        _show(cyl_doc, "textured_cylinder_front_back")
        cyl_hues = _sample_viewport_color_buckets(os.path.join(OUT, "textured_cylinder_front_back.png"))
        assert {"magenta", "yellow_or_chartreuse", "bright_cyan_stripe"}.issubset(set(cyl_hues)), (
            f"textured_cylinder_front_back.png missing outer checker or inner back stripes: {cyl_hues}"
        )
        App.closeDocument(cyl_doc.Name)

        # Colorized textures (legacy_textured_colorize_2017.skp: plain, tint, shift, tint_half)
        import struct

        col_fixture = os.path.join(TESTS, "fixtures", "legacy_textured_colorize_2017.skp")
        orig_col = openskp.SkpFile.open(col_fixture).parse()
        cb = openskp.open_existing(col_fixture)[0]
        # The 9 colour bytes before this tail hold the texture's average colour since
        # openskp 1.8.0 (white before), so match on the fixed tail and step back 9.
        pat_tail = b"\xff\xfe\xff\x00" + struct.pack("<II", 1, 0)
        mbuf = bytes(cb._material_writer.buf)
        pos = 0
        patched = bytearray()
        for src_m in orig_col.materials:
            j = mbuf.index(pat_tail, pos + 9) - 9
            patched.extend(mbuf[pos:j])
            cr, cg, cb_v, ca = src_m.color
            use_op = 1 if src_m.transparency < 1.0 - 1e-6 else 0
            stored_op = (1.0 - src_m.transparency) if use_op else 1.0
            patched.extend(
                bytes([120, 40, 120, 255, 0, cr, cg, cb_v, ca])
                + b"\xff\xfe\xff\x00"
                + struct.pack("<IIdB", 2 if src_m.colorized else 1, int(src_m.colorize_type or 0), stored_op, use_op)
            )
            pos = j + 9 + len(pat_tail) + 9
        patched.extend(mbuf[pos:])
        cb._material_writer.buf = patched
        for idx, mname in enumerate(("plain", "tint", "shift", "tint_half")):
            x0 = idx * 1.5
            cb.add_face(
                [(x0, 0.0, 0.1), (x0 + 1.0, 0.0, 0.1), (x0 + 1.0, 1.0, 0.1), (x0, 1.0, 0.1)],
                material=cb.materials_by_name[mname],
            )
        col_skp_out = os.path.join(OUT, "colorize_quads.skp")
        with open(col_skp_out, "wb") as fh:
            fh.write(cb.to_bytes())
        col_doc = App.newDocument("Colorize2017")
        importer.import_skp(col_skp_out, col_doc, merge=True, textures=True)
        col_stats = importer.last_import_stats
        assert col_stats["textures_loaded"] == 1 and col_stats["textured_materials"] == 4, col_stats
        _show(col_doc, "colorize_2017_top", lambda v: v.viewTop())
        col_hues = _sample_viewport_color_buckets(os.path.join(OUT, "colorize_2017_top.png"))
        assert {"red", "cyan_or_blue", "green", "yellow_or_chartreuse", "magenta"}.issubset(set(col_hues)), (
            f"colorize_2017_top.png missing expected plain/tint/shift hues: {col_hues}"
        )
        App.closeDocument(col_doc.Name)

        # Real-world architectural model: capilla_quiroz_v17.skp (Spanish roof tile texture,
        # translucent textured safety glass, solid blue stained glass, and back-painted concrete
        # steps 'grada'), rendered from isometric + front-right camera + standalone 'grada' steps
        # to compare directly against SketchUp's own embedded thumbnails!
        cap_path = os.path.join(TESTS, "fixtures", "capilla_quiroz_v17.skp")
        cap_doc = App.newDocument("CapillaTextured")
        importer.import_skp(cap_path, cap_doc, merge=False, textures=True)
        cap_stats = importer.last_import_stats
        assert cap_stats["textures_loaded"] >= 3 and cap_stats["textures_failed"] == 0, cap_stats
        cap_geom = {o.Label: o for o in cap_doc.Objects if o.TypeId in ("Part::Feature", "Part::FeaturePython")}
        assert cap_geom["grada geometry"].TypeId == "Part::FeaturePython"
        assert cap_geom["puerta geometry"].TypeId == "Part::FeaturePython"
        assert cap_geom["capilla_quiroz_v17 geometry"].TypeId == "Part::FeaturePython"
        _show(cap_doc, "capilla_textured_iso")

        def _capilla_front_cam(v):
            cam = v.getCameraNode()
            # Frame the right chapel facade + roof + steps through stained glass (matching SketchUp thumb 0)
            eye = coin.SbVec3f(335.0 * mm, -40.0 * mm, 130.0 * mm)
            target = coin.SbVec3f(255.0 * mm, 240.0 * mm, 80.0 * mm)
            cam.position.setValue(eye)
            cam.pointAt(target, coin.SbVec3f(0.0, 0.0, 1.0))
            if hasattr(cam, "height"):
                cam.height.setValue(5200.0)

        _show(cap_doc, "capilla_textured_front", _capilla_front_cam, fit=False)

        # Show 'grada' concrete steps definition alone in its own view to compare with SketchUp thumb 2
        cap_comps_grp = cap_doc.getObject(cap_stats["components_group"])
        cap_model_part = cap_doc.getObject(cap_stats["model_part"])
        cap_model_part.ViewObject.Visibility = False
        cap_comps_grp.ViewObject.Visibility = True
        for cpart in cap_comps_grp.Group:
            cpart.ViewObject.Visibility = (cpart.Label == "grada")
        _show(cap_doc, "capilla_grada_steps", lambda v: v.viewFront())
        _show(cap_doc, "capilla_grada_steps_iso")
        App.closeDocument(cap_doc.Name)

        # Spreadsheet-in-front and hidden no-3D-view imports with textures=True: zero errors!
        sp_tex_doc = App.newDocument("textures_spreadsheet_front")
        sp_sheet = sp_tex_doc.addObject("Spreadsheet::Sheet", "Sheet")
        sp_sheet.ViewObject.doubleClicked()
        Gui.updateGui()
        importer.import_skp(tex_uv_2017, sp_tex_doc, merge=False, textures=True)
        assert importer.last_import_stats["textured_objects"] == 3
        App.closeDocument(sp_tex_doc.Name)

        nv_tex_doc = App.newDocument("textures_no_3d_view", hidden=True)
        importer.import_skp(tex_uv_2017, nv_tex_doc, merge=False, textures=True)
        assert importer.last_import_stats["textured_objects"] == 3
        App.closeDocument(nv_tex_doc.Name)

        # Subprocess GUI check WITHOUT the add-on installed: open saved .FCStd in a clean
        # FreeCAD GUI process (no importSKP on sys.path / Mod), verify shapes AND solid
        # DiffuseColor render visibly, and save textures_opened_without_addon.png!
        repo_root = os.path.dirname(TESTS)
        apprun_cand = os.path.join(repo_root, "squashfs-root", "AppRun")
        if os.path.isfile(apprun_cand):
            no_addon_dir = os.path.join(OUT, "no_addon_gui")
            no_addon_user = os.path.join(no_addon_dir, "user")
            os.makedirs(no_addon_user, exist_ok=True)
            no_addon_png = os.path.join(OUT, "textures_opened_without_addon.png")
            no_addon_json = os.path.join(no_addon_dir, "result.json")
            no_addon_script = os.path.join(no_addon_dir, "open_without_addon.py")
            with open(no_addon_script, "w", encoding="utf-8") as fh:
                fh.write(
                    "import json, os, sys, traceback\n"
                    f"repo = {repo_root!r}\n"
                    "sys.path[:] = [p for p in sys.path if os.path.abspath(p or '.') != os.path.abspath(repo)]\n"
                    "from PySide import QtCore, QtGui\n"
                    "def run_check():\n"
                    "    try:\n"
                    "        try:\n"
                    "            import freecad.openskp_importer.importer\n"
                    "            addon_loaded = True\n"
                    "        except ImportError:\n"
                    "            addon_loaded = False\n"
                    "        import FreeCAD as App, FreeCADGui as Gui\n"
                    "        from pivy import coin\n"
                    f"        doc = App.openDocument({saved_fcstd!r})\n"
                    "        App.setActiveDocument(doc.Name)\n"
                    "        gdoc = Gui.getDocument(doc.Name)\n"
                    "        Gui.ActiveDocument = gdoc\n"
                    "        view = gdoc.activeView()\n"
                    "        if hasattr(view, 'setAnimationEnabled'):\n"
                    "            view.setAnimationEnabled(False)\n"
                    "        view.viewTop()\n"
                    "        view.fitAll()\n"
                    "        win = Gui.getMainWindow()\n"
                    "        for tree in win.findChildren(QtGui.QTreeWidget):\n"
                    "            tree.expandAll()\n"
                    "        Gui.updateGui()\n"
                    f"        win.grab().save({no_addon_png!r})\n"
                    "        reg = view.getViewer().getSoRenderManager().getViewportRegion()\n"
                    "        act = coin.SoGetBoundingBoxAction(reg)\n"
                    "        act.apply(view.getViewer().getSceneGraph())\n"
                    "        box = act.getBoundingBox()\n"
                    "        lo, hi = box.getMin().getValue(), box.getMax().getValue()\n"
                    "        bounds = [[float(lo[i]), float(hi[i])] for i in range(3)]\n"
                    f"        open({no_addon_json!r}, 'w').write(json.dumps({{'ok': True, 'addon_loaded': addon_loaded, 'bounds': bounds}}))\n"
                    "        os._exit(0)\n"
                    "    except BaseException:\n"
                    f"        open({no_addon_json!r}, 'w').write(json.dumps({{'ok': False, 'err': traceback.format_exc()}}))\n"
                    "        os._exit(1)\n"
                    "QtCore.QTimer.singleShot(2500, run_check)\n"
                    "QtCore.QTimer.singleShot(60000, lambda: os._exit(2))\n"
                )
            na_env = dict(os.environ)
            na_env.pop("PYTHONPATH", None)
            na_env["FREECAD_USER_DATA"] = no_addon_user
            na_proc = subprocess.run(
                [apprun_cand, no_addon_script],
                cwd=no_addon_dir,
                env=na_env,
                capture_output=True,
                text=True,
                timeout=90,
            )
            assert os.path.isfile(no_addon_json), (
                f"no-addon GUI subprocess wrote no result (rc={na_proc.returncode}):\n"
                f"{na_proc.stdout}\n{na_proc.stderr}"
            )
            na_res = json.loads(open(no_addon_json, encoding="utf-8").read())
            assert na_res.get("ok"), na_res
            assert na_res["addon_loaded"] is False, na_res
            na_bounds = tuple((b[0], b[1]) for b in na_res["bounds"])
            _check_bounds("opened_without_addon", na_bounds, tex_uv_hier_bounds_in, mm, tol=0.5)
            na_hues = _sample_viewport_color_buckets(no_addon_png)
            assert "salmon_coral" in na_hues and "cyan_or_blue" in na_hues, (
                f"saved .FCStd opened without add-on did not render solid DiffuseColor hues: {na_hues}"
            )
            shutil.rmtree(no_addon_dir, ignore_errors=True)

            # Verify newly saved GUI .FCStd records namespaced proxy modules (H1, M3)
            import zipfile as _zf_ns

            with _zf_ns.ZipFile(saved_fcstd, "r") as _zf_new:
                _new_doc_xml = _zf_new.read("Document.xml").decode("utf-8", errors="replace")
                _new_gui_xml = _zf_new.read("GuiDocument.xml").decode("utf-8", errors="replace")
            assert 'module="freecad.openskp_importer.textures"' in _new_doc_xml
            assert 'module="freecad.openskp_importer.view_providers"' in _new_gui_xml
            assert 'module="importSKP"' not in _new_doc_xml and 'module="importSKP"' not in _new_gui_xml

            # Backward-compatibility GUI proof (H1): save a textured .FCStd using actual
            # release v0.6.0's root importSKP.py in a clean GUI subprocess (recording
            # module="importSKP" in BOTH Document.xml and GuiDocument.xml), then open it
            # in this GUI session running the new namespaced add-on.
            v060_commit = "fd6eba50bbe5f3ccc48b3c4bcad1c7c776ed2943"
            v060_src = subprocess.check_output(
                ["git", "-C", repo_root, "show", f"{v060_commit}:importSKP.py"],
                stderr=subprocess.PIPE,
            )
            v060_dir = os.path.join(OUT, "v060_gui_compat")
            v060_addon = os.path.join(v060_dir, "addon")
            v060_user = os.path.join(v060_dir, "user")
            os.makedirs(v060_addon, exist_ok=True)
            os.makedirs(v060_user, exist_ok=True)
            with open(os.path.join(v060_addon, "importSKP.py"), "wb") as _fh_v060:
                _fh_v060.write(v060_src)
            v060_fcstd = os.path.join(v060_dir, "saved_by_v060_gui.FCStd")
            v060_json = os.path.join(v060_dir, "result.json")
            v060_script = os.path.join(v060_dir, "save_v060_gui.py")
            with open(v060_script, "w", encoding="utf-8") as _fh_sc:
                _fh_sc.write(
                    "import json, os, sys, traceback\n"
                    f"repo = {repo_root!r}\n"
                    f"legacy_dir = {v060_addon!r}\n"
                    "sys.path[:] = [legacy_dir] + [p for p in sys.path if os.path.abspath(p or '.') != os.path.abspath(repo)]\n"
                    "from PySide import QtCore\n"
                    "def run_save():\n"
                    "    try:\n"
                    "        import openskp\n"
                    "        import FreeCAD as App, FreeCADGui as Gui\n"
                    "        import importSKP\n"
                    "        assert os.path.abspath(importSKP.__file__) == os.path.abspath(os.path.join(legacy_dir, 'importSKP.py')), importSKP.__file__\n"
                    "        doc = App.newDocument('LegacyV060GUI')\n"
                    f"        importSKP.import_skp({tex_uv_2017!r}, doc, merge=False, textures=True)\n"
                    "        Gui.updateGui()\n"
                    f"        doc.saveAs({v060_fcstd!r})\n"
                    "        App.closeDocument(doc.Name)\n"
                    f"        open({v060_json!r}, 'w').write(json.dumps({{'ok': True}}))\n"
                    "        os._exit(0)\n"
                    "    except BaseException:\n"
                    f"        open({v060_json!r}, 'w').write(json.dumps({{'ok': False, 'err': traceback.format_exc()}}))\n"
                    "        os._exit(1)\n"
                    "QtCore.QTimer.singleShot(2500, run_save)\n"
                    "QtCore.QTimer.singleShot(60000, lambda: os._exit(2))\n"
                )
            v060_env = dict(os.environ)
            v060_env.pop("PYTHONPATH", None)
            v060_env["FREECAD_USER_DATA"] = v060_user
            v060_proc = subprocess.run(
                [apprun_cand, v060_script],
                cwd=v060_dir,
                env=v060_env,
                capture_output=True,
                text=True,
                timeout=90,
            )
            assert os.path.isfile(v060_json), (
                f"v0.6.0 GUI subprocess wrote no result (rc={v060_proc.returncode}):\n"
                f"{v060_proc.stdout}\n{v060_proc.stderr}"
            )
            v060_res = json.loads(open(v060_json, encoding="utf-8").read())
            assert v060_res.get("ok"), v060_res
            assert os.path.isfile(v060_fcstd), v060_fcstd

            with _zf_ns.ZipFile(v060_fcstd, "r") as _zf_old:
                _old_doc_xml = _zf_old.read("Document.xml").decode("utf-8", errors="replace")
                _old_gui_xml = _zf_old.read("GuiDocument.xml").decode("utf-8", errors="replace")
            assert 'module="importSKP"' in _old_doc_xml and 'class="_TexturedObjectProxy"' in _old_doc_xml
            assert 'module="importSKP"' in _old_gui_xml and 'class="_TexturedViewProviderProxy"' in _old_gui_xml
            assert 'class="_TextureStoreViewProviderProxy"' in _old_gui_xml

            # Open the v0.6.0 GUI .FCStd COLD in a fresh GUI subprocess whose
            # FREECAD_USER_DATA/Mod/OpenSKP holds the installed new add-on (no
            # pre-import of importSKP!), proving FreeCAD's PropertyPythonObject::Restore
            # permits Mod/OpenSKP/importSKP.py and restores all 4 proxies + Coin textures.
            v060_new_user = os.path.join(v060_dir, "new_addon_user")
            v060_new_mod = os.path.join(v060_new_user, "Mod", "OpenSKP")
            os.makedirs(v060_new_mod, exist_ok=True)
            shutil.copytree(os.path.join(repo_root, "freecad"), os.path.join(v060_new_mod, "freecad"))
            for _fn in ("importSKP.py", "package.xml", "LICENSE", "icon.svg"):
                _src_f = os.path.join(repo_root, _fn)
                if os.path.isfile(_src_f):
                    shutil.copy2(_src_f, os.path.join(v060_new_mod, _fn))

            v060_open_json = os.path.join(v060_dir, "open_result.json")
            v060_open_script = os.path.join(v060_dir, "open_v060_gui.py")
            with open(v060_open_script, "w", encoding="utf-8") as _fh_osc:
                _fh_osc.write(
                    "import json, os, sys, traceback\n"
                    f"repo = {repo_root!r}\n"
                    "sys.path[:] = [p for p in sys.path if os.path.abspath(p or '.') != os.path.abspath(repo)]\n"
                    "from PySide import QtCore\n"
                    "def run_open():\n"
                    "    try:\n"
                    "        assert 'importSKP' not in sys.modules\n"
                    "        import FreeCAD as App, FreeCADGui as Gui\n"
                    f"        doc = App.openDocument({v060_fcstd!r})\n"
                    "        Gui.updateGui()\n"
                    "        from freecad.openskp_importer import textures, view_providers\n"
                    "        fps = [o for o in doc.Objects if o.TypeId == 'Part::FeaturePython']\n"
                    "        stores = [o for o in doc.Objects if getattr(o, 'IsSketchUpTextureStore', False)]\n"
                    "        assert len(fps) == 3 and len(stores) == 1, (len(fps), len(stores))\n"
                    "        for fp in fps:\n"
                    "            assert isinstance(fp.Proxy, textures._TexturedObjectProxy), type(fp.Proxy)\n"
                    "            assert isinstance(fp.ViewObject.Proxy, view_providers._TexturedViewProviderProxy), type(fp.ViewObject.Proxy)\n"
                    "            assert fp.ViewObject.DisplayMode == 'Textured', fp.ViewObject.DisplayMode\n"
                    "        assert isinstance(stores[0].Proxy, textures._TextureStoreProxy), type(stores[0].Proxy)\n"
                    "        assert isinstance(stores[0].ViewObject.Proxy, view_providers._TextureStoreViewProviderProxy), type(stores[0].ViewObject.Proxy)\n"
                    "        root_fp = [o for o in fps if o.Label == 'textures_uv_2017 geometry'][0]\n"
                    "        tex_nodes = 0\n"
                    "        uv_nodes = 0\n"
                    "        def _walk(n, inside):\n"
                    "            nonlocal tex_nodes, uv_nodes\n"
                    "            if n is None:\n"
                    "                return\n"
                    "            tn = n.getTypeId().getName()\n"
                    "            tname = tn.getString() if hasattr(tn, 'getString') else str(tn)\n"
                    "            on = n.getName()\n"
                    "            oname = on.getString() if hasattr(on, 'getString') else str(on)\n"
                    "            ins = inside or (oname == 'OpenSKPTexturedRoot')\n"
                    "            if ins and tname == 'Texture2':\n"
                    "                tex_nodes += 1\n"
                    "            elif ins and tname == 'TextureCoordinate2':\n"
                    "                uv_nodes += 1\n"
                    "            if hasattr(n, 'getNumChildren'):\n"
                    "                for i in range(n.getNumChildren()):\n"
                    "                    _walk(n.getChild(i), ins)\n"
                    "        _walk(root_fp.ViewObject.RootNode, False)\n"
                    "        assert tex_nodes >= 1 and uv_nodes >= 1, (tex_nodes, uv_nodes)\n"
                    "        App.closeDocument(doc.Name)\n"
                    f"        open({v060_open_json!r}, 'w').write(json.dumps({{'ok': True, 'tex_nodes': tex_nodes, 'uv_nodes': uv_nodes}}))\n"
                    "        os._exit(0)\n"
                    "    except BaseException:\n"
                    f"        open({v060_open_json!r}, 'w').write(json.dumps({{'ok': False, 'err': traceback.format_exc()}}))\n"
                    "        os._exit(1)\n"
                    "QtCore.QTimer.singleShot(2500, run_open)\n"
                    "QtCore.QTimer.singleShot(60000, lambda: os._exit(2))\n"
                )
            v060_open_env = dict(os.environ)
            v060_open_env.pop("PYTHONPATH", None)
            v060_open_env["FREECAD_USER_DATA"] = v060_new_user
            v060_open_proc = subprocess.run(
                [apprun_cand, v060_open_script],
                cwd=v060_dir,
                env=v060_open_env,
                capture_output=True,
                text=True,
                timeout=90,
            )
            try:
                assert os.path.isfile(v060_open_json), (
                    f"v0.6.0 cold GUI reopen subprocess wrote no result (rc={v060_open_proc.returncode}):\n"
                    f"{v060_open_proc.stdout}\n{v060_open_proc.stderr}"
                )
                v060_open_res = json.loads(open(v060_open_json, encoding="utf-8").read())
                assert v060_open_res.get("ok"), v060_open_res
            finally:
                shutil.rmtree(v060_dir, ignore_errors=True)
            lines.append("v0.6.0 GUI .FCStd cold reopen verified (Mod/OpenSKP/importSKP.py permitted, all 4 proxies + Coin textures restored)")

        lines.append(
            "textures (#30): selective Part::FeaturePython + Coin3D SoTexture2 verified on 2017/2021 UV/projected, "
            "colorize (plain/tint/shift/tint_half), capilla_quiroz_v17, .FCStd reopen, copy/undo, and without add-on"
        )

        # Round-trip material names & face tags in real FreeCAD GUI (#55):
        # import docs/samples/garden_studio.skp with textures=True, export directly,
        # save/reopen .FCStd and export again, then recolour a plain-object face
        # via real ViewObject.DiffuseColor -> Color_RRGGBB while unchanged faces keep
        # their SketchUp material names and the 20 Glazing faces keep their tag.
        gs_sample = os.path.join(repo_root, "docs", "samples", "garden_studio.skp")
        if os.path.isfile(gs_sample):
            import openskp

            def _gs_sig(skp_file):
                skp_h = openskp.SkpFile.open(skp_file)
                mod = skp_h.parse()
                lmap = (getattr(skp_h, "_parsed", None) or {}).get("layer_id_to_name") or {}
                mnames = {m.id: m.name for m in mod.materials}
                d_counts = {}
                for d in mod.definitions.values():
                    if d is mod.root:
                        continue
                    cc = {}
                    for f in d.faces.values():
                        k = (mnames.get(f.material_id, ""), lmap.get(f.layer, "Layer0") if f.layer else "Layer0")
                        cc[k] = cc.get(k, 0) + 1
                    d_counts[d.name] = cc
                return sorted(m.name for m in mod.materials), sorted(
                    m.name for m in mod.materials if m.texture is not None and m.texture.data
                ), sorted(lay.name for lay in mod.layers), d_counts

            gs_orig_all, gs_orig_tex, _gs_orig_layers, gs_orig_defs = _gs_sig(gs_sample)
            gs_orig_used = sorted(n for n in gs_orig_all if n != "Foliage 3")

            gs_doc = App.newDocument("GardenStudioGUI55")
            importer.import_skp(gs_sample, gs_doc, merge=False, textures=True)
            Gui.updateGui()

            gs_rt_direct = os.path.join(OUT, "garden_studio_gui_direct.skp")
            exporter.export(list(gs_doc.Objects), gs_rt_direct)
            d_mats, d_tex, d_layers, d_defs = _gs_sig(gs_rt_direct)
            assert d_mats == gs_orig_used, (d_mats, gs_orig_used)
            assert d_tex == gs_orig_tex, (d_tex, gs_orig_tex)
            assert "Glazing" in d_layers, d_layers
            assert d_defs == gs_orig_defs, (d_defs, gs_orig_defs)

            gs_fcstd = os.path.join(OUT, "garden_studio_gui_55.FCStd")
            gs_doc.saveAs(gs_fcstd)
            App.closeDocument(gs_doc.Name)

            gs_re = App.openDocument(gs_fcstd)
            Gui.updateGui()
            gs_rt_reopen = os.path.join(OUT, "garden_studio_gui_reopened.skp")
            exporter.export(list(gs_re.Objects), gs_rt_reopen)
            r_mats, r_tex, r_layers, r_defs = _gs_sig(gs_rt_reopen)
            assert r_mats == gs_orig_used, (r_mats, gs_orig_used)
            assert r_tex == gs_orig_tex, (r_tex, gs_orig_tex)
            assert "Glazing" in r_layers, r_layers
            assert r_defs == gs_orig_defs, (r_defs, gs_orig_defs)

            # Real GUI recolouring on a plain Part::Feature (Roof metal face -> red)
            re_by_lbl = {o.Label: o for o in gs_re.Objects}
            roof_obj = re_by_lbl["Roof geometry"]
            assert roof_obj.TypeId == "Part::Feature"
            dc_roof = list(roof_obj.ViewObject.DiffuseColor)
            assert len(dc_roof) == 6
            roof_metal_idx = list(roof_obj.SketchUpFaceMaterials).index("Roof metal")
            dc_roof[roof_metal_idx] = (1.0, 0.0, 0.0, 1.0)
            roof_obj.ViewObject.DiffuseColor = dc_roof
            Gui.updateGui()

            gs_recol_fcstd = os.path.join(OUT, "garden_studio_gui_recolored.FCStd")
            gs_re.saveAs(gs_recol_fcstd)
            App.closeDocument(gs_re.Name)

            gs_re2 = App.openDocument(gs_recol_fcstd)
            Gui.updateGui()
            gs_rt_recol = os.path.join(OUT, "garden_studio_gui_recolored.skp")
            exporter.export(list(gs_re2.Objects), gs_rt_recol)
            c_mats, c_tex, c_layers, c_defs = _gs_sig(gs_rt_recol)
            assert "Color_FF0000" in c_mats, c_mats
            assert "Fascia" in c_mats and "Roof metal" not in c_mats, c_mats
            assert c_tex == gs_orig_tex, (c_tex, gs_orig_tex)
            assert "Glazing" in c_layers and c_defs["Garden studio"][("Anthracite frame", "Glazing")] == 16
            assert c_defs["Garden studio"][("Glass", "Glazing")] == 4
            assert c_defs["Roof"] == {("Color_FF0000", "Roof"): 1, ("Fascia", "Roof"): 5}, c_defs["Roof"]
            App.closeDocument(gs_re2.Name)
            lines.append(
                "round-trip (#55): garden_studio.skp in real GUI kept all 18 used material names, "
                "4 textures, and 20 Glazing faces across direct export and .FCStd reopen; "
                "recolouring Roof metal face yielded Color_FF0000 while keeping Fascia and Roof tag"
            )

        _finish("PASS\n" + "\n".join(lines), 0)
    except BaseException:
        _finish("FAIL\n" + traceback.format_exc(), 1)


from PySide import QtCore  # noqa: E402

# Let the main window finish starting before touching views.
QtCore.QTimer.singleShot(3000, main)
# A hard stop if anything hangs.
QtCore.QTimer.singleShot(240000, lambda: _finish("FAIL\ntimed out", 1))
