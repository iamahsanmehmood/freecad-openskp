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
    from freecad.openskp_importer import importer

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
    finally:
        for name, value in saved.items():
            if value is None:
                params.RemBool(name)
            else:
                params.SetBool(name, value)
    print("test_preferences: OK (defaults table, defaults not stored, MergeOnImport's three states)", flush=True)


_harness.run(_main)
