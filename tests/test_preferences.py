"""Run with FreeCAD's own headless interpreter:

    freecadcmd tests/test_preferences.py

The import options and how they are stored (#57): the table the preferences page shows
(importer.IMPORT_PREFERENCES) holds the defaults the importer uses; a value equal to its
default is removed, not stored; MergeOnImport has a third state, not stored, that means
"decide by the size of the model"; and values set before under Tools > Edit parameters
are read as they are.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import _harness  # noqa: E402  - freecadcmd exits 0 on a failing script; see tests/_harness.py
_harness.enable_repo_package()


def _main():
    import FreeCAD as App
    from freecad.openskp_importer import importer, preferences

    assert importer._PARAM_PATH == "User parameter:BaseApp/Preferences/Mod/OpenSKP", importer._PARAM_PATH
    names = [name for name, _label, _default, _text in importer.IMPORT_PREFERENCES]
    assert names == ["MakeSolids", "ImportAssemblies", "FitCurvedSurfaces", "ImportAnnotations", "ImportTextures"], names
    defaults = {name: default for name, _label, default, _text in importer.IMPORT_PREFERENCES}
    # The defaults the README documents and the importer has always used.
    assert defaults == {
        "MakeSolids": False,
        "ImportAssemblies": False,
        "FitCurvedSurfaces": False,
        "ImportAnnotations": True,
        "ImportTextures": False,
    }, defaults
    for name, label, _default, text in importer.IMPORT_PREFERENCES:
        assert label and text.endswith("."), (name, label, text)

    params = App.ParamGet(importer._PARAM_PATH)
    all_names = names + ["MergeOnImport"]
    saved = {name: importer._stored_bool_preference(name) for name in all_names}
    try:
        for name in all_names:
            params.RemBool(name)

        # Nothing stored: every option is its default, MergeOnImport is "not set".
        for name in names:
            assert importer._stored_bool_preference(name) is None, name
            assert importer._bool_preference(name) is defaults[name], name
        assert importer._merge_on_import_preference() is None

        for name in names:
            # Set to the other value: stored.
            importer.set_bool_preference(name, not defaults[name])
            assert importer._stored_bool_preference(name) is (not defaults[name]), name
            assert importer._bool_preference(name) is (not defaults[name]), name
            # Set back to the default: removed, so a later change of default reaches the user.
            importer.set_bool_preference(name, defaults[name])
            assert importer._stored_bool_preference(name) is None, name
            assert importer._bool_preference(name) is defaults[name], name

        # A value stored before, under Tools > Edit parameters, is read as it is, even
        # when it equals the default.
        params.SetBool("ImportAnnotations", True)
        assert importer._stored_bool_preference("ImportAnnotations") is True
        params.SetBool("MakeSolids", True)
        assert importer._bool_preference("MakeSolids") is True

        # MergeOnImport: True and False are both stored; None removes it.
        for value in (True, False):
            importer.set_bool_preference("MergeOnImport", value)
            assert importer._merge_on_import_preference() is value, value
        importer.set_bool_preference("MergeOnImport", None)
        assert importer._merge_on_import_preference() is None
        assert importer._resolve_import_layout(None, 10) == (False, "automatic")
        assert importer._resolve_import_layout(None, 5000) == (True, "automatic")
        importer.set_bool_preference("MergeOnImport", False)
        assert importer._resolve_import_layout(None, 5000) == (False, "preference")

        # saveSettings() all-or-nothing rollback: if a write fails partway through,
        # every preference returns to its exact pre-save stored state (including an
        # explicitly stored default) and the error is reported to Report view.
        class _FakeCombo:
            def __init__(self, idx):
                self._idx = idx

            def currentIndex(self):
                return self._idx

        class _FakeCheck:
            def __init__(self, checked):
                self._checked = checked

            def isChecked(self):
                return self._checked

        for name in all_names:
            params.RemBool(name)
        params.SetBool("MergeOnImport", False)
        params.SetBool("MakeSolids", True)
        params.SetBool("ImportAnnotations", True)  # explicitly stored default
        before = {name: importer._stored_bool_preference(name) for name in all_names}
        assert before == {
            "MakeSolids": True,
            "ImportAssemblies": None,
            "FitCurvedSurfaces": None,
            "ImportAnnotations": True,
            "ImportTextures": None,
            "MergeOnImport": False,
        }, before

        page = preferences.OpenSKPPreferencesPage.__new__(preferences.OpenSKPPreferencesPage)
        page._importer = importer
        page.form = None
        page.merge = _FakeCombo(2)  # True (Always merge)
        page.checks = {
            "MakeSolids": _FakeCheck(False),
            "ImportAssemblies": _FakeCheck(True),
            "FitCurvedSurfaces": _FakeCheck(True),
            "ImportAnnotations": _FakeCheck(False),
            "ImportTextures": _FakeCheck(True),
        }

        orig_set = importer.set_bool_preference
        orig_print_error = App.Console.PrintError
        errors = []
        calls = []

        def _failing_set(name, value):
            calls.append((name, value))
            if name == "ImportAssemblies":
                raise RuntimeError("simulated parameter write failure")
            return orig_set(name, value)

        importer.set_bool_preference = _failing_set
        App.Console.PrintError = lambda msg: errors.append(str(msg))
        try:
            page.saveSettings()
        finally:
            importer.set_bool_preference = orig_set
            App.Console.PrintError = orig_print_error

        assert [c[0] for c in calls] == ["MergeOnImport", "MakeSolids", "ImportAssemblies"], calls
        after_fail = {name: importer._stored_bool_preference(name) for name in all_names}
        assert after_fail == before, f"rollback failed: expected {before!r}, got {after_fail!r}"
        assert any("simulated parameter write failure" in e for e in errors), errors

        # Normal saveSettings() writes every changed option and omits defaults.
        page.saveSettings()
        after_ok = {name: importer._stored_bool_preference(name) for name in all_names}
        assert after_ok == {
            "MakeSolids": None,
            "ImportAssemblies": True,
            "FitCurvedSurfaces": True,
            "ImportAnnotations": False,
            "ImportTextures": True,
            "MergeOnImport": True,
        }, after_ok
    finally:
        for name, value in saved.items():
            if value is None:
                params.RemBool(name)
            else:
                params.SetBool(name, value)
    print(
        "test_preferences: OK (defaults table, defaults not stored, MergeOnImport's three states, "
        "saveSettings all-or-nothing rollback)",
        flush=True,
    )


_harness.run(_main)
