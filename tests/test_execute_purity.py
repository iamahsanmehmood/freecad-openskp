"""Run with FreeCAD's headless interpreter:

    freecadcmd tests/test_execute_purity.py

Verifies review H2 (``execute()`` and ``onChanged()`` purity + observer-driven
paste resolution):
1. ``_TexturedObjectProxy.execute()`` is a pure no-op: calling it directly on
   an unlinked textured object in a document without a store creates 0 objects,
   edits 0 other objects, and does not touch any ViewObject or import GUI code.
2. ``_TextureStoreProxy.execute()`` and ``_TextureStoreProxy.onChanged()`` are
   pure no-ops: calling them directly with unlinked textured objects present
   creates 0 objects, edits 0 other objects, and touches 0 ViewObjects.
3. Pasting a textured object into a document without a store resolves via
   ``_TextureDocumentObserver`` inside an undo transaction and leaves nothing
   touched or marked for recompute (``doc.isTouched() is False``, no object in
   ``Touched``/``Recompute`` state, ``mustExecute() is False``). Undo/redo
   cleanly rolls back and restores the attached texture store.
4. Pasting when an outer transaction is already open does not prematurely
   commit the outer transaction; aborting the outer transaction rolls back both
   the pasted object and the created texture store.
5. Pasting an unresolved textured object (no source doc or cache) creates no
   store and leaves nothing touched; adding a store later resolves it via the
   observer without calling ``_notify_texture_store_updated`` manually and
   still leaves nothing touched.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
FIXTURES = os.path.join(HERE, "fixtures")
sys.path.insert(0, HERE)
sys.path.insert(0, REPO)

import _harness  # noqa: E402
_harness.enable_repo_package()

import FreeCAD as App  # noqa: E402

from freecad.openskp_importer import importer, textures  # noqa: E402


def _assert_doc_clean(doc, stage: str) -> None:
    assert not doc.isTouched(), (
        f"{stage}: document {doc.Name} is still touched; "
        f"object states = {[(o.Name, list(o.State), o.mustExecute()) for o in doc.Objects]}"
    )
    for obj in doc.Objects:
        state = list(obj.State)
        assert "Touched" not in state, f"{stage}: {obj.Name} is still Touched ({state})"
        assert "Recompute" not in state, f"{stage}: {obj.Name} is still marked Recompute ({state})"
        assert not obj.mustExecute(), f"{stage}: {obj.Name}.mustExecute() is still True"


def _assert_console_isolated(stage: str) -> None:
    assert "freecad.openskp_importer.view_providers" not in sys.modules, (
        f"{stage}: console session imported view_providers"
    )
    assert "pivy" not in sys.modules, f"{stage}: console session imported pivy"


def check_execute_and_onchanged_are_pure():
    """Calling ``execute()`` / ``onChanged()`` directly never creates objects,
    edits other objects, or touches ViewObjects."""
    src_doc = App.newDocument("PuritySrc")
    dst_doc = App.newDocument("PurityDst")
    try:
        importer.import_skp(
            os.path.join(FIXTURES, "textures_uv_2017.skp"),
            src_doc,
            merge=False,
            textures=True,
        )
        _assert_doc_clean(src_doc, "after import_skp")
        src_fps = [o for o in src_doc.Objects if o.TypeId == "Part::FeaturePython"]
        assert src_fps, "expected textured FeaturePython objects in source doc"
        src_obj = src_fps[0]

        # Paste into a fresh document with NO store.
        pasted = dst_doc.copyObject(src_obj, False)
        assert len(dst_doc.Objects) == 1
        assert pasted.SketchUpTextureStore is None

        # Direct _TexturedObjectProxy.execute() must be a pure no-op!
        before_names = [o.Name for o in dst_doc.Objects]
        pasted.Proxy.execute(pasted)
        assert [o.Name for o in dst_doc.Objects] == before_names, (
            "execute() must not create or remove objects"
        )
        assert pasted.SketchUpTextureStore is None, (
            "execute() must not link or mutate SketchUpTextureStore"
        )
        _assert_console_isolated("after direct _TexturedObjectProxy.execute")

        # Direct _TextureStoreProxy.execute() and onChanged() must also be pure no-ops!
        # Create a second unlinked object in src_doc with the same UVs and verify
        # calling store.Proxy.execute / onChanged does NOT mutate it.
        src_store = [o for o in src_doc.Objects if getattr(o, "IsSketchUpTextureStore", False)][0]
        unlinked = src_doc.addObject("Part::FeaturePython", "UnlinkedPeer")
        unlinked.addProperty("App::PropertyLinkHidden", "SketchUpTextureStore", "SketchUp", "")
        unlinked.addProperty("App::PropertyString", "SketchUpFaceUVsJSON", "SketchUp", "")
        unlinked.Shape = src_obj.Shape
        unlinked.SketchUpFaceUVsJSON = src_obj.SketchUpFaceUVsJSON
        unlinked.Proxy = textures._TexturedObjectProxy(unlinked)
        assert unlinked.SketchUpTextureStore is None

        src_names_before = [o.Name for o in src_doc.Objects]
        src_store.Proxy.execute(src_store)
        src_store.Proxy.onChanged(src_store, "TexturePack")
        src_store.Proxy.onChanged(src_store, "MaterialsJSON")
        assert [o.Name for o in src_doc.Objects] == src_names_before
        assert unlinked.SketchUpTextureStore is None, (
            "_TextureStoreProxy.execute/onChanged must not edit other objects"
        )
        _assert_console_isolated("after direct _TextureStoreProxy.execute/onChanged")
    finally:
        App.closeDocument(dst_doc.Name)
        App.closeDocument(src_doc.Name)

    print("check_execute_and_onchanged_are_pure: OK")


def check_paste_into_doc_without_store_leaves_nothing_touched():
    """Pasting a textured object into a document without a store resolves via
    ``_TextureDocumentObserver`` inside a transaction and leaves nothing
    touched or marked for recompute."""
    src_doc = App.newDocument("PasteCleanSrc")
    dst_doc = App.newDocument("PasteCleanDst")
    try:
        importer.import_skp(
            os.path.join(FIXTURES, "textures_uv_2017.skp"),
            src_doc,
            merge=False,
            textures=True,
        )
        src_obj = [o for o in src_doc.Objects if o.TypeId == "Part::FeaturePython"][0]

        dst_doc.UndoMode = 1
        assert not any(getattr(o, "IsSketchUpTextureStore", False) for o in dst_doc.Objects)

        dst_doc.openTransaction("User paste")
        pasted = dst_doc.copyObject(src_obj, False)
        dst_doc.commitTransaction()

        # Recompute runs empty execute() and then triggers slotRecomputedDocument -> observer flush.
        dst_doc.recompute()

        stores = [o for o in dst_doc.Objects if getattr(o, "IsSketchUpTextureStore", False)]
        assert len(stores) == 1, f"expected 1 created store, got {len(stores)}"
        assert pasted.SketchUpTextureStore == stores[0], "pasted object was not linked to store"
        assert "Attach SketchUp textures" in list(dst_doc.UndoNames), (
            f"expected observer transaction in UndoNames, got {dst_doc.UndoNames}"
        )
        _assert_doc_clean(dst_doc, "after paste into storeless doc + recompute")

        mats, blobs = textures._resolve_object_materials_and_blobs(pasted)
        assert mats and blobs, "resolved texture store is empty"

        # Undo must cleanly undo the observer transaction, and redo must restore it.
        dst_doc.undo()
        assert pasted.SketchUpTextureStore is None
        assert not [o for o in dst_doc.Objects if getattr(o, "IsSketchUpTextureStore", False)]
        dst_doc.redo()
        stores_after = [o for o in dst_doc.Objects if getattr(o, "IsSketchUpTextureStore", False)]
        assert len(stores_after) == 1
        assert pasted.SketchUpTextureStore == stores_after[0]
        dst_doc.recompute()
        _assert_doc_clean(dst_doc, "after undo + redo + recompute")
        _assert_console_isolated("after paste without store")
    finally:
        App.closeDocument(dst_doc.Name)
        App.closeDocument(src_doc.Name)

    print("check_paste_into_doc_without_store_leaves_nothing_touched: OK")


def check_outer_transaction_preserved_and_abortable():
    """When the caller already has an open transaction, observer paste
    resolution joins it instead of committing it early."""
    src_doc = App.newDocument("OuterTxSrc")
    dst_doc = App.newDocument("OuterTxDst")
    try:
        importer.import_skp(
            os.path.join(FIXTURES, "textures_uv_2017.skp"),
            src_doc,
            merge=False,
            textures=True,
        )
        src_obj = [o for o in src_doc.Objects if o.TypeId == "Part::FeaturePython"][0]

        dst_doc.UndoMode = 1
        dst_doc.openTransaction("Caller transaction")
        pasted = dst_doc.copyObject(src_obj, False)
        dst_doc.recompute()

        assert pasted.SketchUpTextureStore is not None
        assert getattr(dst_doc, "HasPendingTransaction", False), (
            "observer must not commit a caller's open transaction"
        )
        _assert_doc_clean(dst_doc, "inside caller transaction after recompute")

        # Aborting the caller transaction must remove both pasted object and created store.
        dst_doc.abortTransaction()
        assert len(dst_doc.Objects) == 0, f"abortTransaction left objects behind: {[o.Name for o in dst_doc.Objects]}"
    finally:
        App.closeDocument(dst_doc.Name)
        App.closeDocument(src_doc.Name)

    print("check_outer_transaction_preserved_and_abortable: OK")


def check_unresolved_paste_and_late_store_via_observer():
    """An unresolved paste creates no store and leaves nothing touched; adding
    the missing store later links it via the observer (no manual notify)."""
    src_doc = App.newDocument("LateObsSrc")
    try:
        importer.import_skp(
            os.path.join(FIXTURES, "textures_uv_2017.skp"),
            src_doc,
            merge=False,
            textures=True,
        )
        src_obj = [o for o in src_doc.Objects if o.TypeId == "Part::FeaturePython"][0]
        src_store = [o for o in src_doc.Objects if getattr(o, "IsSketchUpTextureStore", False)][0]
        saved_uv = src_obj.SketchUpFaceUVsJSON
        saved_shape = src_obj.Shape.copy()
        s_mats, s_blobs = textures._read_store_pack(src_store)
        saved_mats = dict(s_mats)
        saved_blobs = dict(s_blobs.items())
    finally:
        App.closeDocument(src_doc.Name)

    # Clear process caches so no open doc or cache holds the textures.
    textures._PROCESS_MAT_CACHE.clear()
    textures._PROCESS_TEX_CACHE.clear()
    textures._STORE_UNPACK_CACHE.clear()

    dst_doc = App.newDocument("LateObsDst")
    try:
        dst_doc.UndoMode = 1
        fp = dst_doc.addObject("Part::FeaturePython", "OrphanTex")
        fp.addProperty("App::PropertyLinkHidden", "SketchUpTextureStore", "SketchUp", "")
        fp.addProperty("App::PropertyString", "SketchUpFaceUVsJSON", "SketchUp", "")
        fp.Shape = saved_shape
        fp.SketchUpFaceUVsJSON = saved_uv
        fp.Proxy = textures._TexturedObjectProxy(fp)

        dst_doc.recompute()
        assert fp.SketchUpTextureStore is None
        assert not [o for o in dst_doc.Objects if getattr(o, "IsSketchUpTextureStore", False)]
        _assert_doc_clean(dst_doc, "after unresolved paste + recompute")

        # Now add the store later WITHOUT calling _notify_texture_store_updated manually.
        late_store = textures._ensure_document_texture_store(dst_doc, saved_blobs, saved_mats)
        dst_doc.recompute()
        assert fp.SketchUpTextureStore == late_store, (
            "observer did not link unresolved object after late store arrived"
        )
        _assert_doc_clean(dst_doc, "after late store + recompute")
        _assert_console_isolated("after late store observer test")
    finally:
        App.closeDocument(dst_doc.Name)

    print("check_unresolved_paste_and_late_store_via_observer: OK")


def main():
    check_execute_and_onchanged_are_pure()
    check_paste_into_doc_without_store_leaves_nothing_touched()
    check_outer_transaction_preserved_and_abortable()
    check_unresolved_paste_and_late_store_via_observer()
    print("ALL EXECUTE PURITY TESTS PASSED")


if __name__ == "__main__":
    main()
