"""Run with FreeCAD's headless interpreter:

    freecadcmd tests/test_namespace.py

Verifies the ``freecad.openskp_importer`` package split (H1, M3):
1. Console/headless code (``importer``, ``exporter``, ``textures``, and the
   thin root ``importSKP`` proxy shim) never imports ``view_providers`` or
   ``pivy`` during import, textured import, ``.FCStd`` save/reopen, or export.
2. Root ``importSKP.py`` only re-exports the four legacy proxy classes
   (``_TexturedObjectProxy``, ``_TextureStoreProxy``,
   ``_TexturedViewProviderProxy``, ``_TextureStoreViewProviderProxy``).
3. Newly saved ``.FCStd`` documents record ``freecad.openskp_importer.textures``
   as the proxy module (not root ``importSKP``).
4. A real ``.FCStd`` document saved by release ``v0.6.0`` (whose ``Document.xml``
   records ``module="importSKP"``) still opens cleanly with live proxies,
   intact texture store blobs, and working round-trip export — while still
   never importing Coin ``view_providers`` in console mode.
"""
import os
import subprocess
import sys
import tempfile
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, REPO)

import _harness  # noqa: E402
_harness.enable_repo_package()

RELEASE_0_6_0_COMMIT = "fd6eba50bbe5f3ccc48b3c4bcad1c7c776ed2943"


def _assert_console_isolated(stage: str) -> None:
    assert "freecad.openskp_importer.view_providers" not in sys.modules, (
        f"{stage}: console code imported freecad.openskp_importer.view_providers"
    )
    assert "pivy" not in sys.modules, f"{stage}: console code imported pivy"


def check_shim_surface_and_console_isolation():
    import FreeCAD as App
    from freecad.openskp_importer import exporter, importer, textures

    _assert_console_isolated("after importing package modules")

    import importSKP

    _assert_console_isolated("after importing root importSKP shim")
    expected_proxies = {
        "_TexturedObjectProxy",
        "_TextureStoreProxy",
        "_TexturedViewProviderProxy",
        "_TextureStoreViewProviderProxy",
    }
    assert set(importSKP.__all__) == expected_proxies, importSKP.__all__
    assert set(dir(importSKP)) == expected_proxies, dir(importSKP)
    assert importSKP._TexturedObjectProxy is textures._TexturedObjectProxy
    assert importSKP._TextureStoreProxy is textures._TextureStoreProxy
    for removed in ("open", "insert", "export", "import_skp", "IMPORT_PREFERENCES"):
        assert not hasattr(importSKP, removed), f"root importSKP shim must not expose {removed!r}"
    _assert_console_isolated("after inspecting non-GUI proxies on importSKP")

    # Newly saved .FCStd documents must record the namespaced module path.
    fixture = os.path.join(HERE, "fixtures", "textures_uv_2017.skp")
    with tempfile.TemporaryDirectory() as tmp:
        new_fcstd = os.path.join(tmp, "new_namespace.FCStd")
        doc = App.newDocument("NewNamespaceDoc")
        try:
            importer.import_skp(fixture, doc, merge=False, textures=True)
            doc.saveAs(new_fcstd)
        finally:
            App.closeDocument(doc.Name)

        with zipfile.ZipFile(new_fcstd, "r") as zf:
            doc_xml = zf.read("Document.xml").decode("utf-8", errors="replace")
        assert 'module="freecad.openskp_importer.textures"' in doc_xml, (
            "newly saved .FCStd must record module='freecad.openskp_importer.textures'"
        )
        assert 'module="importSKP"' not in doc_xml, (
            "newly saved .FCStd must not record legacy module='importSKP'"
        )

        reopened = App.openDocument(new_fcstd)
        try:
            fps = [o for o in reopened.Objects if o.TypeId == "Part::FeaturePython"]
            stores = [o for o in reopened.Objects if getattr(o, "IsSketchUpTextureStore", False)]
            assert len(fps) == 3 and len(stores) == 1
            assert all(isinstance(o.Proxy, textures._TexturedObjectProxy) for o in fps)
            assert isinstance(stores[0].Proxy, textures._TextureStoreProxy)
            out_skp = os.path.join(tmp, "reexport.skp")
            exporter.export(list(reopened.Objects), out_skp)
            assert os.path.isfile(out_skp) and os.path.getsize(out_skp) > 0
        finally:
            App.closeDocument(reopened.Name)

    _assert_console_isolated("after textured import, save, reopen, and export")
    print("check_shim_surface_and_console_isolation: OK")


def check_open_v060_release_fcstd():
    """Creates a real .FCStd using actual release v0.6.0's root importSKP.py
    in a clean freecadcmd subprocess, verifies Document.xml records legacy
    module='importSKP', and opens it with the new namespaced add-on."""
    import FreeCAD as App
    import openskp
    from freecad.openskp_importer import exporter, textures

    legacy_src = subprocess.check_output(
        ["git", "-C", REPO, "show", f"{RELEASE_0_6_0_COMMIT}:importSKP.py"],
        stderr=subprocess.PIPE,
    )
    fixture = os.path.join(HERE, "fixtures", "textures_uv_2017.skp")
    assert os.path.isfile(fixture), fixture

    with tempfile.TemporaryDirectory() as tmp:
        legacy_dir = os.path.join(tmp, "v060_addon")
        os.makedirs(legacy_dir, exist_ok=True)
        with open(os.path.join(legacy_dir, "importSKP.py"), "wb") as fh:
            fh.write(legacy_src)

        legacy_fcstd = os.path.join(tmp, "saved_by_v060.FCStd")
        gen_script = os.path.join(tmp, "save_v060.py")
        with open(gen_script, "w", encoding="utf-8") as fh:
            fh.write(
                "import os, sys\n"
                f"repo = {REPO!r}\n"
                f"legacy_dir = {legacy_dir!r}\n"
                "sys.path[:] = [legacy_dir] + [p for p in sys.path if os.path.abspath(p or '.') != os.path.abspath(repo)]\n"
                "import openskp\n"
                "import FreeCAD as App\n"
                "import importSKP\n"
                "assert os.path.abspath(importSKP.__file__) == os.path.abspath(os.path.join(legacy_dir, 'importSKP.py')), importSKP.__file__\n"
                "doc = App.newDocument('LegacyV060')\n"
                f"importSKP.import_skp({fixture!r}, doc, merge=False, textures=True)\n"
                f"doc.saveAs({legacy_fcstd!r})\n"
                "App.closeDocument(doc.Name)\n"
            )

        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        env["FREECAD_USER_DATA"] = os.path.join(tmp, "v060_user")
        os.makedirs(env["FREECAD_USER_DATA"], exist_ok=True)
        proc = subprocess.run(
            [sys.executable, gen_script],
            cwd=tmp,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert os.path.isfile(legacy_fcstd), (
            f"v0.6.0 subprocess failed to save .FCStd (rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )

        with zipfile.ZipFile(legacy_fcstd, "r") as zf:
            doc_xml = zf.read("Document.xml").decode("utf-8", errors="replace")
        assert 'module="importSKP"' in doc_xml, "v0.6.0 .FCStd did not record legacy module='importSKP'"
        assert 'class="_TexturedObjectProxy"' in doc_xml
        assert 'class="_TextureStoreProxy"' in doc_xml
        assert "freecad.openskp_importer" not in doc_xml

        # Open the v0.6.0 document in the current process running the namespaced add-on.
        reopened = App.openDocument(legacy_fcstd)
        try:
            fps = [o for o in reopened.Objects if o.TypeId == "Part::FeaturePython"]
            stores = [o for o in reopened.Objects if getattr(o, "IsSketchUpTextureStore", False)]
            assert len(fps) == 3, f"expected 3 textured objects from v0.6.0 .FCStd, got {len(fps)}"
            assert len(stores) == 1, f"expected 1 texture store from v0.6.0 .FCStd, got {len(stores)}"
            for fp in fps:
                assert isinstance(fp.Proxy, textures._TexturedObjectProxy), (fp.Name, type(fp.Proxy))
                assert fp.SketchUpTextureStore is stores[0], fp.Name
                assert not fp.Shape.isNull() and len(fp.Shape.Faces) > 0, fp.Name
            assert isinstance(stores[0].Proxy, textures._TextureStoreProxy), type(stores[0].Proxy)

            mats, blobs = textures._read_store_pack(stores[0])
            assert len(mats) >= 2 and len(blobs) >= 2, (mats.keys(), blobs.keys())

            # Re-exporting the opened v0.6.0 document preserves textured materials.
            rt_skp = os.path.join(tmp, "v060_roundtrip.skp")
            exporter.export(list(reopened.Objects), rt_skp)
            rt_model = openskp.SkpFile.open(rt_skp).parse()
            rt_tex_mats = [m for m in rt_model.materials if m.texture is not None and m.texture.data]
            assert len(rt_tex_mats) >= 2, [m.name for m in rt_model.materials]
        finally:
            App.closeDocument(reopened.Name)

    _assert_console_isolated("after opening v0.6.0 .FCStd in headless mode")

    # Finally verify lazy ViewProvider re-exports on the root importSKP shim.
    import importSKP

    vp_cls = importSKP._TexturedViewProviderProxy
    store_vp_cls = importSKP._TextureStoreViewProviderProxy
    from freecad.openskp_importer import view_providers

    assert vp_cls is view_providers._TexturedViewProviderProxy
    assert store_vp_cls is view_providers._TextureStoreViewProviderProxy
    print("check_open_v060_release_fcstd: OK (v0.6.0 .FCStd opens cleanly via root importSKP proxy shim)")


def main():
    check_shim_surface_and_console_isolation()
    check_open_v060_release_fcstd()


_harness.run(main)
