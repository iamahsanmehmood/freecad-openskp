"""Run with FreeCAD's headless interpreter:

    freecadcmd tests/test_undo.py

Verifies review M1 (single undo step for import and clean rollback on failure):
1. ``import_skp()`` and ``insert()`` wrap the build in a single
   ``"Import SketchUp"`` undo transaction across hierarchy, merged, textured,
   and annotated imports: one ``doc.undo()`` removes every imported object
   while keeping pre-existing objects intact, and one ``doc.redo()`` restores
   everything (including the texture store and links).
2. Any exception (including ``KeyboardInterrupt`` / ``BaseException``) raised
   mid-build calls ``abortTransaction()`` so zero half-built objects, texture
   stores, or annotations are left behind and pre-existing objects stay intact.
3. ``open()`` parses before calling ``App.newDocument()`` so a missing or
   damaged ``.skp`` never creates an empty document, and a mid-build failure
   closes the newly created document so nothing is left behind.
4. ``insert()`` targeting a non-existent document name likewise leaves no
   empty document on parse or build failure.
5. When a caller already owns an open transaction, ``import_skp()`` joins it
   instead of splitting or prematurely committing it.
"""
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
FIXTURES = os.path.join(HERE, "fixtures")
sys.path.insert(0, HERE)
sys.path.insert(0, REPO)

import _harness  # noqa: E402
_harness.enable_repo_package()

import FreeCAD as App  # noqa: E402

from freecad.openskp_importer import importer, textures  # noqa: E402


def _add_existing_box(doc):
    doc.UndoMode = 1
    doc.openTransaction("Initial box")
    box = doc.addObject("Part::Box", "ExistingBox")
    doc.recompute()
    doc.commitTransaction()
    return box


def check_import_and_insert_are_single_undo_step():
    """Hierarchy + textures, annotations, merged, and insert() each record one
    ``Import SketchUp`` transaction undone and redone in a single step."""
    tex_skp = os.path.join(FIXTURES, "textures_uv_2017.skp")
    annot_skp = os.path.join(FIXTURES, "annotations_2017.skp")

    # 1a. Hierarchy + textures via import_skp
    doc = App.newDocument("UndoTexHier")
    try:
        _add_existing_box(doc)
        assert [o.Name for o in doc.Objects] == ["ExistingBox"]
        undo_before = list(doc.UndoNames)

        importer.import_skp(tex_skp, doc, merge=False, textures=True)
        assert not doc.HasPendingTransaction
        assert not doc.isTouched()
        assert len(doc.Objects) > 3
        assert len(doc.UndoNames) == len(undo_before) + 1, doc.UndoNames
        assert doc.UndoNames[0] == "Import SketchUp", doc.UndoNames
        imported_count = len(doc.Objects)

        # Single undo removes everything imported, keeping ExistingBox intact.
        doc.undo()
        assert [o.Name for o in doc.Objects] == ["ExistingBox"], [o.Name for o in doc.Objects]

        # Single redo restores all imported objects and texture links.
        doc.redo()
        assert len(doc.Objects) == imported_count
        stores = [o for o in doc.Objects if getattr(o, "IsSketchUpTextureStore", False)]
        fps = [o for o in doc.Objects if o.TypeId == "Part::FeaturePython"]
        assert len(stores) == 1 and len(fps) >= 1
        assert all(fp.SketchUpTextureStore == stores[0] for fp in fps)
    finally:
        App.closeDocument(doc.Name)

    # 1b. Merged + annotations via import_skp
    doc_m = App.newDocument("UndoMergedAnnot")
    try:
        _add_existing_box(doc_m)
        undo_before = list(doc_m.UndoNames)
        importer.import_skp(annot_skp, doc_m, merge=True, annotations=True)
        assert len(doc_m.Objects) > 2
        assert len(doc_m.UndoNames) == len(undo_before) + 1, doc_m.UndoNames
        assert doc_m.UndoNames[0] == "Import SketchUp", doc_m.UndoNames

        doc_m.undo()
        assert [o.Name for o in doc_m.Objects] == ["ExistingBox"], [o.Name for o in doc_m.Objects]
    finally:
        App.closeDocument(doc_m.Name)

    # 1c. File > Import entry point (insert) into an existing document
    doc_ins = App.newDocument("UndoInsert")
    try:
        _add_existing_box(doc_ins)
        undo_before = list(doc_ins.UndoNames)
        ret = importer.insert(tex_skp, doc_ins.Name)
        assert ret is doc_ins
        assert len(doc_ins.Objects) > 1
        assert len(doc_ins.UndoNames) == len(undo_before) + 1, doc_ins.UndoNames
        assert doc_ins.UndoNames[0] == "Import SketchUp", doc_ins.UndoNames

        doc_ins.undo()
        assert [o.Name for o in doc_ins.Objects] == ["ExistingBox"], [o.Name for o in doc_ins.Objects]
    finally:
        App.closeDocument(doc_ins.Name)

    print("check_import_and_insert_are_single_undo_step: OK")


def check_failed_import_aborts_transaction_cleanly():
    """Mid-build failures in hierarchy (textured) and merged layouts leave
    zero half-built objects behind and keep pre-existing objects intact."""
    tex_skp = os.path.join(FIXTURES, "textures_uv_2017.skp")

    # 2a. Hierarchy + textures raises RuntimeError mid-build
    doc_h = App.newDocument("AbortHier")
    orig_place = importer._HierarchyImport._place
    try:
        _add_existing_box(doc_h)

        def _boom_place(self_hi, inst, inh_m, vis):
            res = orig_place(self_hi, inst, inh_m, vis)
            if self_hi.stats.get("textured_objects", 0) >= 1:
                raise RuntimeError("simulated mid-hierarchy failure")
            return res

        importer._HierarchyImport._place = _boom_place
        raised = False
        try:
            importer.import_skp(tex_skp, doc_h, merge=False, textures=True)
        except RuntimeError as exc:
            assert "simulated mid-hierarchy failure" in str(exc)
            raised = True
        assert raised
        assert not doc_h.HasPendingTransaction
        assert not textures._ACTIVE_IMPORT_TEX_CTX_BY_DOC
        assert [o.Name for o in doc_h.Objects] == ["ExistingBox"], [o.Name for o in doc_h.Objects]
    finally:
        importer._HierarchyImport._place = orig_place
        App.closeDocument(doc_h.Name)

    # 2b. Merged layout raises KeyboardInterrupt (BaseException) after creating objects
    doc_m = App.newDocument("AbortMerged")
    orig_merged = importer._import_merged
    try:
        _add_existing_box(doc_m)

        def _boom_merged(doc, model, stats, progress, **kw):
            doc.addObject("Part::Feature", "HalfBuiltMerged")
            raise KeyboardInterrupt("simulated user cancel")

        importer._import_merged = _boom_merged
        raised = False
        try:
            importer.import_skp(tex_skp, doc_m, merge=True, textures=False)
        except KeyboardInterrupt:
            raised = True
        assert raised
        assert not doc_m.HasPendingTransaction
        assert [o.Name for o in doc_m.Objects] == ["ExistingBox"], [o.Name for o in doc_m.Objects]
    finally:
        importer._import_merged = orig_merged
        App.closeDocument(doc_m.Name)

    # 2c. Document with UndoMode == 0 (headless default): fallback cleanup still removes all half-built objects
    doc_u0 = App.newDocument("AbortUndoOff")
    orig_place_u0 = importer._HierarchyImport._place
    try:
        doc_u0.UndoMode = 0
        doc_u0.addObject("Part::Box", "ExistingBox")

        def _boom_u0(self_hi, inst, inh_m, vis):
            res = orig_place_u0(self_hi, inst, inh_m, vis)
            if self_hi.stats.get("textured_objects", 0) >= 1:
                raise RuntimeError("simulated mid-import failure with UndoMode=0")
            return res

        importer._HierarchyImport._place = _boom_u0
        raised = False
        try:
            importer.import_skp(tex_skp, doc_u0, merge=False, textures=True)
        except RuntimeError:
            raised = True
        assert raised
        assert not textures._ACTIVE_IMPORT_TEX_CTX_BY_DOC
        assert [o.Name for o in doc_u0.Objects] == ["ExistingBox"], [o.Name for o in doc_u0.Objects]
    finally:
        importer._HierarchyImport._place = orig_place_u0
        App.closeDocument(doc_u0.Name)

    print("check_failed_import_aborts_transaction_cleanly: OK")


def check_open_and_insert_leave_no_empty_doc_on_failure():
    """``open()`` parses before calling ``App.newDocument()`` and closes the
    new document if building fails; ``insert()`` with a non-existent document
    name does the same."""
    tex_skp = os.path.join(FIXTURES, "textures_uv_2017.skp")

    with tempfile.TemporaryDirectory() as tmp:
        bad_skp = os.path.join(tmp, "corrupt_model.skp")
        with open(bad_skp, "wb") as fh:
            fh.write(b"not a valid sketchup file at all")
        missing_skp = os.path.join(tmp, "does_not_exist.skp")

        before_docs = set(App.listDocuments().keys())

        # 3a. Corrupt file in open(): App.newDocument must NOT even be called!
        orig_new_doc = App.newDocument
        new_doc_calls = []

        def _spy_new_doc(*args, **kwargs):
            new_doc_calls.append(args)
            return orig_new_doc(*args, **kwargs)

        App.newDocument = _spy_new_doc
        try:
            for bad_path in (bad_skp, missing_skp):
                raised = False
                try:
                    importer.open(bad_path)
                except Exception:
                    raised = True
                assert raised, f"expected open({bad_path}) to raise"
            assert new_doc_calls == [], f"open() created a document before parsing: {new_doc_calls}"
            assert set(App.listDocuments().keys()) == before_docs

            # 3b. insert() with non-existent docname on corrupt file also never creates a doc!
            raised = False
            try:
                importer.insert(bad_skp, "NeverCreatedTarget")
            except Exception:
                raised = True
            assert raised
            assert new_doc_calls == [], f"insert() created a document before parsing: {new_doc_calls}"
            assert set(App.listDocuments().keys()) == before_docs
        finally:
            App.newDocument = orig_new_doc

    # 3c. Mid-build failure in open(): newly created document must be closed!
    orig_place = importer._HierarchyImport._place
    before_docs = set(App.listDocuments().keys())
    try:
        def _boom_open(self_hi, inst, inh_m, vis):
            orig_place(self_hi, inst, inh_m, vis)
            raise RuntimeError("simulated mid-open failure")

        importer._HierarchyImport._place = _boom_open
        raised = False
        try:
            importer.open(tex_skp)
        except RuntimeError as exc:
            assert "simulated mid-open failure" in str(exc)
            raised = True
        assert raised
        assert set(App.listDocuments().keys()) == before_docs, (
            f"open() left document behind on build failure: {set(App.listDocuments().keys()) - before_docs}"
        )
    finally:
        importer._HierarchyImport._place = orig_place

    # 3d. Successful open() creates the named document cleanly.
    opened = importer.open(tex_skp)
    try:
        assert opened is not None
        assert opened.Label == "textures_uv_2017"
        assert len(opened.Objects) >= 1
        assert not opened.isTouched()
        if getattr(opened, "UndoMode", 0):
            assert opened.UndoNames and opened.UndoNames[0] == "Import SketchUp", opened.UndoNames
    finally:
        App.closeDocument(opened.Name)

    print("check_open_and_insert_leave_no_empty_doc_on_failure: OK")


def check_caller_transaction_is_respected():
    """If the caller already opened a transaction, ``import_skp()`` joins it
    without committing it prematurely."""
    tex_skp = os.path.join(FIXTURES, "textures_uv_2017.skp")
    doc = App.newDocument("CallerTx")
    try:
        doc.UndoMode = 1
        doc.openTransaction("Caller batch")
        doc.addObject("Part::Box", "CallerBox")
        importer.import_skp(tex_skp, doc, merge=True, textures=False)
        assert doc.HasPendingTransaction, "import_skp committed caller's open transaction"
        doc.commitTransaction()
        assert doc.UndoNames[0] == "Caller batch", doc.UndoNames
        doc.undo()
        assert len(doc.Objects) == 0, [o.Name for o in doc.Objects]
    finally:
        App.closeDocument(doc.Name)

    print("check_caller_transaction_is_respected: OK")


def main():
    check_import_and_insert_are_single_undo_step()
    check_failed_import_aborts_transaction_cleanly()
    check_open_and_insert_leave_no_empty_doc_on_failure()
    check_caller_transaction_is_respected()
    print("ALL UNDO AND FAILURE CLEANUP TESTS PASSED")


_harness.run(main)
