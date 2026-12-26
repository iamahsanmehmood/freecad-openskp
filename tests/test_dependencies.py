"""Run with FreeCAD's headless interpreter:

    freecadcmd tests/test_dependencies.py

Checks external PyPI ``openskp`` dependency handling (no ``vendor/`` copy):
- ``openskp`` is imported from the Python environment (not inside this repo)
- ``openskp`` still imports and parses all fixtures without ``mapbox_earcut`` (#3)
- missing ``openskp``, missing ``defusedxml`` (#62), or outdated ``openskp``
  (< 1.10.0) prints one clear message in FreeCAD's Report View with no traceback
  and creates no stray document in ``open()`` / ``insert()`` / ``export()``
- public ``openskp.transforms`` wrappers match plain matrix/point
  helpers across rotations, non-uniform scale, shear, mirroring, and scale term
- local ``_describe_image_format`` identifies all supported image headers
"""
import glob
import importlib
import importlib.metadata
import os
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, REPO)

import _harness  # noqa: E402
_harness.enable_repo_package()


def _capture_console_errors(app_mod):
    """Temporarily captures ``App.Console.PrintError`` messages."""
    captured = []
    orig_print_error = app_mod.Console.PrintError

    def _fake_print_error(msg):
        captured.append(str(msg))

    app_mod.Console.PrintError = _fake_print_error
    return captured, orig_print_error


def check_no_vendor_and_installed_openskp():
    from freecad.openskp_importer import importer

    assert not os.path.exists(os.path.join(REPO, "vendor")), (
        "vendor/ directory must be removed now that openskp is a PyPI dependency"
    )
    assert importer.openskp is not None, "openskp failed to import"
    assert importer._OPENSKP_LOAD_ERROR is None, importer._OPENSKP_LOAD_ERROR
    openskp_file = os.path.abspath(getattr(importer.openskp, "__file__", "") or "")
    vendor_prefix = os.path.abspath(os.path.join(REPO, "vendor")) + os.sep
    local_pkg_prefix = os.path.abspath(os.path.join(REPO, "openskp")) + os.sep
    assert openskp_file and not openskp_file.startswith(vendor_prefix) and not openskp_file.startswith(local_pkg_prefix), (
        f"openskp should be loaded from the Python environment, not {openskp_file!r}"
    )
    ver = importer._parse_version_tuple(getattr(importer.openskp, "__version__", ""))
    assert ver is not None and ver >= importer.MIN_OPENSKP_VERSION, (
        f"expected openskp>={importer.MIN_OPENSKP_VERSION_STR}, got {ver!r}"
    )
    print(f"check_no_vendor_and_installed_openskp: OK (openskp {importer.openskp.__version__})")


def check_parses_without_earcut():
    """Regression test for freecad-openskp#3 using the installed openskp."""
    saved = {
        k: v
        for k, v in sys.modules.items()
        if k == "openskp"
        or k.startswith("openskp.")
        or k == "mapbox_earcut"
        or k.startswith("mapbox_earcut.")
    }
    try:
        for k in list(saved):
            sys.modules.pop(k, None)
        sys.modules["mapbox_earcut"] = None

        import openskp

        assert openskp._core.mapbox_earcut is None, "mapbox_earcut should be unavailable"
        fixtures = sorted(glob.glob(os.path.join(HERE, "fixtures", "*.skp")))
        assert fixtures, "no fixtures found"
        for path in fixtures:
            model = openskp.SkpFile.open(path).parse()
            for definition in list(model.definitions.values()) + [model.root]:
                list(openskp.loose_edge_runs(definition))
        print(f"check_parses_without_earcut: OK ({len(fixtures)} fixtures parsed without mapbox_earcut)")
    finally:
        for k in list(sys.modules):
            if (
                k == "openskp"
                or k.startswith("openskp.")
                or k == "mapbox_earcut"
                or k.startswith("mapbox_earcut.")
            ):
                sys.modules.pop(k, None)
        sys.modules.update(saved)


def check_missing_dependency_and_version_errors():
    import FreeCAD as App
    from freecad.openskp_importer import exporter, importer

    fixture = os.path.join(HERE, "fixtures", "SU_File.skp")
    assert os.path.isfile(fixture), f"missing fixture {fixture}"
    docs_before = set(App.listDocuments().keys())

    # 1. Missing openskp: import prints ONE clear error, open/insert/export return
    #    None without traceback or new documents, import_skp raises ImportError.
    saved_openskp = {
        k: v for k, v in sys.modules.items() if k == "openskp" or k.startswith("openskp.")
    }
    captured, orig_err = _capture_console_errors(App)
    try:
        for k in list(saved_openskp):
            sys.modules.pop(k, None)
        sys.modules["openskp"] = None

        importlib.reload(importer)
        assert importer.openskp is None
        assert len(captured) == 1, f"expected 1 import error, got {captured!r}"
        assert "openskp" in captured[0] and "1.10.0" in captured[0], captured[0]
        assert "Addon Manager" in captured[0] and "pip install" in captured[0], captured[0]

        # First open() right after import must not duplicate the error or create a doc.
        assert importer.open(fixture) is None
        assert len(captured) == 1, f"open() right after import duplicated error: {captured!r}"
        assert set(App.listDocuments().keys()) == docs_before

        # Second open() in the same session must report the error again.
        assert importer.open(fixture) is None
        assert len(captured) == 2, f"repeat open() should report error: {captured!r}"
        assert set(App.listDocuments().keys()) == docs_before

        # insert() into a non-existent doc must return None without creating it.
        assert importer.insert(fixture, "NeverCreatedMissingDepDoc") is None
        assert len(captured) == 3, captured
        assert set(App.listDocuments().keys()) == docs_before

        # export() must return None and not write a file.
        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = os.path.join(tmpdir, "should_not_exist.skp")
            assert exporter.export([], out_path) is None
            assert not os.path.exists(out_path)
            assert len(captured) == 4, captured

        # Direct Python API import_skp() must raise ImportError and not create a doc.
        raised = None
        try:
            importer.import_skp(fixture, doc=None)
        except ImportError as exc:
            raised = str(exc)
        assert raised is not None and "openskp" in raised and "1.10.0" in raised, raised
        assert set(App.listDocuments().keys()) == docs_before
    finally:
        App.Console.PrintError = orig_err
        for k in list(sys.modules):
            if k == "openskp" or k.startswith("openskp."):
                sys.modules.pop(k, None)
        sys.modules.update(saved_openskp)
        importlib.reload(importer)

    # 2. Missing defusedxml (#62): prints ONE clear error mentioning python3-defusedxml.
    saved_deps = {
        k: v
        for k, v in sys.modules.items()
        if k == "defusedxml"
        or k.startswith("defusedxml.")
        or k == "openskp"
        or k.startswith("openskp.")
    }
    captured, orig_err = _capture_console_errors(App)
    try:
        for k in list(saved_deps):
            sys.modules.pop(k, None)
        sys.modules["defusedxml"] = None

        importlib.reload(importer)
        assert importer.openskp is None
        assert len(captured) == 1, f"expected 1 defusedxml error, got {captured!r}"
        assert "defusedxml" in captured[0], captured[0]
        assert "python3-defusedxml" in captured[0], captured[0]
        assert "Addon Manager" in captured[0], captured[0]
        assert importer.open(fixture) is None
        assert len(captured) == 1, captured
        assert set(App.listDocuments().keys()) == docs_before

        # Both openskp and defusedxml missing -> single combined message.
        sys.modules["openskp"] = None
        mod, err = importer._load_openskp()
        assert mod is None and err is not None
        assert "openskp>=1.10.0" in err and "defusedxml" in err and "python3-defusedxml" in err, err
    finally:
        App.Console.PrintError = orig_err
        for k in list(sys.modules):
            if (
                k == "defusedxml"
                or k.startswith("defusedxml.")
                or k == "openskp"
                or k.startswith("openskp.")
            ):
                sys.modules.pop(k, None)
        sys.modules.update(saved_deps)
        importlib.reload(importer)

    # 3. Outdated openskp (1.7.0 < 1.10.0): prints ONE clear upgrade error.
    saved_openskp = {
        k: v for k, v in sys.modules.items() if k == "openskp" or k.startswith("openskp.")
    }
    captured, orig_err = _capture_console_errors(App)
    try:
        for k in list(saved_openskp):
            sys.modules.pop(k, None)
        fake_old = types.ModuleType("openskp")
        fake_old.__version__ = "1.7.0"
        sys.modules["openskp"] = fake_old

        importlib.reload(importer)
        assert importer.openskp is None
        assert len(captured) == 1, f"expected 1 version error, got {captured!r}"
        assert "1.7.0" in captured[0] and "1.10.0" in captured[0], captured[0]
        assert "pip install --upgrade" in captured[0], captured[0]

        raised = None
        try:
            importer.import_skp(fixture, doc=None)
        except ImportError as exc:
            raised = str(exc)
        assert raised is not None and "1.7.0" in raised and "1.10.0" in raised, raised

        # Unknown/unparseable version sentinel ("0.0.0+unknown") without dist metadata.
        fake_old.__version__ = "0.0.0+unknown"
        orig_meta_version = importlib.metadata.version

        def _missing_meta(pkg_name):
            raise importlib.metadata.PackageNotFoundError(pkg_name)

        importlib.metadata.version = _missing_meta
        try:
            mod, err = importer._load_openskp()
            assert mod is None and err is not None
            assert "1.10.0" in err and "could not be determined" in err, err
        finally:
            importlib.metadata.version = orig_meta_version
    finally:
        App.Console.PrintError = orig_err
        for k in list(sys.modules):
            if k == "openskp" or k.startswith("openskp."):
                sys.modules.pop(k, None)
        sys.modules.update(saved_openskp)
        importlib.reload(importer)

    assert importer.openskp is not None and importer._OPENSKP_LOAD_ERROR is None
    print("check_missing_dependency_and_version_errors: OK (missing openskp, defusedxml, combined, old/unknown version)")


def check_only_public_openskp():
    """The Addon Manager installs the openskp version FreeCAD pins, so a
    private function could change without a release of this add-on
    (openskp#896, FreeCAD/Addons#216)."""
    import re

    folder = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "freecad", "openskp_importer")
    private = re.compile(r"openskp(\.\w+)*\._[a-z]|from openskp(\.\w+)* import .*\b_[a-z]"
                         r"|openskp\.legacy|from openskp import .*\blegacy\b|\b_parsed\b")
    for name in sorted(os.listdir(folder)):
        if name.endswith(".py"):
            with open(os.path.join(folder, name), encoding="utf-8") as f:
                for number, line in enumerate(f, 1):
                    assert not private.search(line), f"{name}:{number} uses private openskp code: {line.strip()}"
    print("check_only_public_openskp: OK")


def check_public_transforms_parity():
    from freecad.openskp_importer import importer

    def full(m):
        """The 13 numbers of an instance matrix with the scale term applied."""
        s = m[12] if len(m) > 12 else 1.0
        return [v * s for v in m[:12]]

    def apply(m, p):
        m = full(m)
        return tuple(sum(m[3 * r + c] * p[c] for c in range(3)) + m[9 + r] for r in range(3))

    def product(ma, mb):
        a, b = full(ma), full(mb)
        linear = [sum(a[3 * r + k] * b[3 * k + c] for k in range(3)) for r in range(3) for c in range(3)]
        return linear + list(apply(ma, b[9:12])) + [1.0]

    matrices = [
        [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0],
        [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 12.5, -7.25, 3.5, 1.0],
        [0.0, -3.0, 0.0, 2.0, 0.0, 0.0, 0.0, 0.0, 0.5, 10.0, 20.0, -5.0, 1.0],
        [-1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 50.0, 100.0, 0.0, 1.0],
        [1.0, 0.5, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 100.0, 100.0, 0.0, 1.0],
        [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 2000.0, 0.0, 0.0, 0.01],
        [0.0, -1.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 4.0, -8.0, 12.0, 2.5],
        [1.0, 0.2, -0.1, 0.0, 1.5, 0.3, 0.1, -0.2, 0.8, 1.0, 2.0, 3.0],  # 12-element
    ]
    pts = [(0.0, 0.0, 0.0), (1.0, 2.0, 3.0), (-4.5, 7.25, 11.0)]

    for m in matrices:
        for pt in pts:
            got = importer._transform_inch_point(pt, m)
            want = apply(m, pt)
            for a, b in zip(got, want):
                assert abs(a - b) <= 1e-12, f"transform mismatch for {m}: {got} != {want}"

    for ma in matrices:
        for mb in matrices:
            got = importer._multiply_m13(ma, mb)
            want = product(ma, mb)
            assert len(got) == 13 and len(want) == 13
            for a, b in zip(got, want):
                assert abs(a - b) <= 1e-11, f"multiply mismatch: {got} != {want}"

    assert importer._transform_inch_point((1, 2, 3), None) == (1.0, 2.0, 3.0)
    assert importer._multiply_m13(None, matrices[5]) == full(matrices[5]) + [1.0]
    assert importer._multiply_m13(matrices[5], None) == full(matrices[5]) + [1.0]
    print("check_public_transforms_parity: OK")


def check_describe_image_format():
    from freecad.openskp_importer import textures

    cases = [
        (b"II*\x00rest", "", "TIFF"),
        (b"MM\x00*rest", "", "TIFF"),
        (b"BM\x00\x00rest", "", "BMP"),
        (b"GIF89arest", "", "GIF"),
        (b"RIFF\x00\x00\x00\x00WEBPrest", "", "WebP"),
        (b"8BPSrest", "", "PSD"),
        (b"DDS rest", "", "DDS"),
        (b"\x00\x00\x00\x0cjP  rest", "", "JPEG 2000"),
        (b"\x00" * 32 + b"TRUEVISION-XFILE.\x00", "", "TGA"),
        (b"\x89PNG\r\n\x1a\ncorrupt", "brick.png", "PNG"),
        (b"\x00\x01\x02\x03", "", "an unrecognized format"),
    ]
    for data, fname, expected in cases:
        got = textures._describe_image_format(data, fname)
        assert got == expected, f"for {fname!r}: expected {expected!r}, got {got!r}"
    print("check_describe_image_format: OK")


def main():
    check_no_vendor_and_installed_openskp()
    check_parses_without_earcut()
    check_missing_dependency_and_version_errors()
    check_only_public_openskp()
    check_public_transforms_parity()
    check_describe_image_format()


_harness.run(main)
