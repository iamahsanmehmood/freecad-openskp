"""Checks the SketchUp page under Edit > Preferences > Import-Export (#57) in FreeCAD's real
GUI, with the add-on installed the way the Addon Manager installs it.

Run by CI under a virtual display, in a fresh FreeCAD whose user data directory holds a
copy of the repository in Mod/OpenSKP (see the "gui" job in .github/workflows/ci.yml):

    FREECAD_USER_DATA=<dir> GUI_OUT=gui-out xvfb-run FreeCAD tests/gui_preferences.py

It checks that FreeCAD ran the add-on's freecad/openskp_importer/init_gui.py at startup,
opens the Preferences dialog, finds the page, checks that it shows the stored values,
changes some, presses OK and checks what was stored. Writes PASS or the failure to
$GUI_OUT/preferences_result.txt and a picture of the page next to it, then exits.
"""
import os
import sys
import traceback

OUT = os.path.abspath(os.environ.get("GUI_OUT", "gui-out"))
os.makedirs(OUT, exist_ok=True)


def _finish(text, code):
    with open(os.path.join(OUT, "preferences_result.txt"), "w") as f:
        f.write(text + "\n")
    sys.stdout.write(text + "\n")
    sys.stdout.flush()
    os._exit(code)


def _select_page(dialog, title, QtWidgets, QtCore):
    """Selects the page called ``title`` in the dialog's list of pages, wherever FreeCAD's
    version keeps it. Returns whether it found it."""
    for view in dialog.findChildren(QtWidgets.QAbstractItemView):
        model = view.model()
        if model is None:
            continue
        hits = model.match(
            model.index(0, 0), QtCore.Qt.DisplayRole, title, 1, QtCore.Qt.MatchExactly | QtCore.Qt.MatchRecursive
        )
        if hits:
            view.setCurrentIndex(hits[0])
            # Some FreeCAD versions switch pages on a click, not on the current index.
            view.clicked.emit(hits[0])
            return True
    return False


def main():
    try:
        import FreeCAD as App
        import FreeCADGui as Gui
        from PySide import QtCore

        try:
            from PySide import QtWidgets
        except ImportError:
            from PySide import QtGui as QtWidgets

        lines = []
        assert "freecad.openskp_importer.init_gui" in sys.modules, (
            "FreeCAD did not run freecad/openskp_importer/init_gui.py at startup"
        )
        from freecad.openskp_importer import importer

        installed = os.path.normcase(os.path.abspath(importer.__file__))
        user_mod = os.path.normcase(os.path.join(App.getUserAppDataDir(), "Mod"))
        assert installed.startswith(user_mod), (installed, user_mod)
        lines.append(f"init_gui ran at startup; importer from {importer.__file__}")

        params = App.ParamGet(importer._PARAM_PATH)
        names = [name for name, _l, _d, _t in importer.IMPORT_PREFERENCES]
        for name in names + ["MergeOnImport"]:
            params.RemBool(name)
        # Values set before under Tools > Edit parameters.
        params.SetBool("MakeSolids", True)
        params.SetBool("MergeOnImport", False)

        seen = {}

        def inspect_and_accept():
            try:
                dialog = QtWidgets.QApplication.activeModalWidget()
                assert dialog is not None, "no Preferences dialog open"
                merge = dialog.findChild(QtWidgets.QComboBox, "MergeOnImport")
                assert merge is not None, "the SketchUp page is not in the Preferences dialog"
                checks = {name: dialog.findChild(QtWidgets.QCheckBox, name) for name in names}
                assert all(checks.values()), {n: c is not None for n, c in checks.items()}
                seen["shown"] = (merge.currentIndex(), {n: c.isChecked() for n, c in checks.items()})
                seen["selected"] = _select_page(dialog, "SketchUp", QtWidgets, QtCore)
                QtCore.QTimer.singleShot(1500, lambda: change_and_accept(dialog, merge, checks))
            except BaseException:
                seen["error"] = traceback.format_exc()
                dialog = QtWidgets.QApplication.activeModalWidget()
                if dialog is not None:
                    dialog.reject()

        def change_and_accept(dialog, merge, checks):
            try:
                seen["page_visible"] = merge.isVisible()
                dialog.grab().save(os.path.join(OUT, "preferences_sketchup.png"))
                merge.setCurrentIndex(0)  # automatic
                checks["MakeSolids"].setChecked(False)  # back to its default
                checks["ImportTextures"].setChecked(True)
                checks["ImportAnnotations"].setChecked(False)
                dialog.accept()
            except BaseException:
                seen["error"] = traceback.format_exc()
                dialog = QtWidgets.QApplication.activeModalWidget()
                if dialog is not None:
                    dialog.reject()

        QtCore.QTimer.singleShot(3000, inspect_and_accept)
        Gui.showPreferences("Import-Export")
        if "error" in seen:
            raise AssertionError(seen["error"])
        assert "shown" in seen, "the Preferences dialog did not open"

        merge_index, shown = seen["shown"]
        assert merge_index == 1, f"MergeOnImport false should show 'Always keep the components', got item {merge_index}"
        want_shown = {
            "MakeSolids": True,
            "ImportAssemblies": False,
            "FitCurvedSurfaces": False,
            "ImportAnnotations": True,
            "ImportTextures": False,
        }
        assert shown == want_shown, shown
        lines.append(f"page shows the stored values and the defaults: {shown}, layout item {merge_index}")

        stored = {name: importer._stored_bool_preference(name) for name in names + ["MergeOnImport"]}
        want_stored = {
            "MakeSolids": None,
            "ImportAssemblies": None,
            "FitCurvedSurfaces": None,
            "ImportAnnotations": False,
            "ImportTextures": True,
            "MergeOnImport": None,
        }
        assert stored == want_stored, stored
        lines.append(f"after OK, stored: {stored} (defaults not stored)")
        assert seen.get("page_visible"), "the SketchUp page did not show when selected in the dialog"
        lines.append("the page shows when SketchUp is selected under Import-Export (picture saved)")
        for name in names + ["MergeOnImport"]:
            params.RemBool(name)

        # Verify translations directory is shipped and loading a test .qm translates the
        # real Qt preferences page widgets (window title, group box, combo choices, checkboxes, notes).
        import tempfile
        import defusedxml.ElementTree as ET
        from freecad.openskp_importer import preferences

        ts_path = os.path.join(os.path.dirname(importer.__file__), "resources", "translations", "OpenSKP.ts")
        assert os.path.isfile(ts_path), f"missing installed OpenSKP.ts at {ts_path}"
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import _harness

        ts_root = ET.parse(ts_path).getroot()
        tr_entries = []
        for ctx_el in ts_root.findall("context"):
            ctx_name = (ctx_el.findtext("name") or "").strip()
            for msg_el in ctx_el.findall("message"):
                src = msg_el.findtext("source") or ""
                tr_entries.append((ctx_name, src, f"[ZZ] {src}"))
        with tempfile.TemporaryDirectory() as tr_tmp:
            qm_path = os.path.join(tr_tmp, "OpenSKP_zz.qm")
            _harness.compile_test_qm(tr_entries, qm_path)
            App.Qt.removeTranslators()
            assert App.Qt.installTranslator(qm_path), f"failed to install test .qm {qm_path}"
            try:
                tpage = preferences.OpenSKPPreferencesPage()
                assert tpage.form.windowTitle() == "[ZZ] SketchUp", tpage.form.windowTitle()
                gboxes = tpage.form.findChildren(QtWidgets.QGroupBox)
                assert gboxes and gboxes[0].title() == "[ZZ] Import", [g.title() for g in gboxes]
                combo_texts = [tpage.merge.itemText(i) for i in range(tpage.merge.count())]
                assert len(combo_texts) == len(preferences.MERGE_CHOICES), combo_texts
                assert all(t.startswith("[ZZ] ") for t in combo_texts), combo_texts
                for opt_name, cb in tpage.checks.items():
                    assert cb.text().startswith("[ZZ] "), (opt_name, cb.text())
                lbl_texts = [lb.text() for lb in tpage.form.findChildren(QtWidgets.QLabel)]
                assert lbl_texts and all(t.startswith("[ZZ] ") for t in lbl_texts), lbl_texts
                lines.append(
                    f"translated preferences page verified ({len(combo_texts)} choices, "
                    f"{len(tpage.checks)} checkboxes, {len(lbl_texts)} labels)"
                )
            finally:
                App.Qt.removeTranslators()

        _finish("PASS\n" + "\n".join(lines), 0)
    except BaseException:
        _finish("FAIL\n" + traceback.format_exc(), 1)


main()
