"""Run with FreeCAD's own headless interpreter:

    freecadcmd tests/test_translations.py

Verifies FreeCAD Addon Index review item M4 (Qt translations):
1. ``freecad/openskp_importer/resources/translations/OpenSKP.ts`` parses as valid
   Qt Linguist 2.1 XML, contains only unfinished template entries (no machine
   translations), and matches 100% of ``translate("OpenSKP", ...)`` and
   ``QT_TRANSLATE_NOOP("OpenSKP", ...)`` source literals in the package.
2. With a temporary test-language ``.qm`` file compiled from ``OpenSKP.ts`` and
   loaded via ``App.Qt.installTranslator()``, preferences texts, progress bar
   text, undo labels, and document tree labels (``SketchUp textures``,
   ``SketchUp components``, ``Annotations``, ``(hidden in SketchUp)``,
   ``geometry``) all change to the loaded language.
3. Importing, saving ``.FCStd``, reopening, and exporting ``.skp`` with the test
   language loaded produces the exact same exported ``.skp`` result (definitions,
   instances, faces, hidden faces, tags, materials, texture blobs) as in English,
   and an English-saved ``.FCStd`` (0.6.0 / 0.7.0 style) opens, re-saves, and
   exports identically while the test language is active.
"""
import ast
import hashlib
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, REPO)

import _harness  # noqa: E402 - freecadcmd exits 0 on uncaught exceptions
_harness.enable_repo_package()


def _load_ts_catalog():
    import defusedxml.ElementTree as ET

    ts_path = os.path.join(REPO, "freecad", "openskp_importer", "resources", "translations", "OpenSKP.ts")
    assert os.path.isfile(ts_path), f"missing source catalog {ts_path}"
    root = ET.parse(ts_path).getroot()
    assert root.tag == "TS" and root.attrib.get("version") == "2.1", (root.tag, root.attrib)

    ts_entries = {}
    for ctx_el in root.findall("context"):
        ctx_name = (ctx_el.findtext("name") or "").strip()
        assert ctx_name, "empty <context><name> in OpenSKP.ts"
        for msg_el in ctx_el.findall("message"):
            src = msg_el.findtext("source")
            assert src is not None and src != "", f"empty <source> in {ts_path}"
            tr_el = msg_el.find("translation")
            assert tr_el is not None, f"missing <translation> for {src!r}"
            assert tr_el.attrib.get("type") == "unfinished" and not (tr_el.text or "").strip(), (
                f"template OpenSKP.ts must keep unfinished empty translations, got {tr_el.attrib!r} {tr_el.text!r}"
            )
            ts_entries.setdefault(ctx_name, set()).add(src)
    return ts_path, ts_entries


def check_ts_catalog_matches_source():
    ts_path, ts_entries = _load_ts_catalog()
    pkg_dir = os.path.join(REPO, "freecad", "openskp_importer")
    src_entries = {}
    for fn in sorted(os.listdir(pkg_dir)):
        if not fn.endswith(".py"):
            continue
        tree = ast.parse(open(os.path.join(pkg_dir, fn), encoding="utf-8").read(), filename=fn)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fname = (
                node.func.id
                if isinstance(node.func, ast.Name)
                else (node.func.attr if isinstance(node.func, ast.Attribute) else None)
            )
            if fname not in ("translate", "QT_TRANSLATE_NOOP") or len(node.args) < 2:
                continue
            ctx_arg, src_arg = node.args[0], node.args[1]
            assert isinstance(ctx_arg, ast.Constant) and isinstance(ctx_arg.value, str), (
                f"{fn}:{node.lineno}: {fname} context must be a string literal"
            )
            if isinstance(src_arg, ast.Constant) and isinstance(src_arg.value, str):
                src_entries.setdefault(ctx_arg.value, set()).add(src_arg.value)

    assert set(ts_entries) == set(src_entries) == {"OpenSKP"}, (set(ts_entries), set(src_entries))
    missing = src_entries["OpenSKP"] - ts_entries["OpenSKP"]
    extra = ts_entries["OpenSKP"] - src_entries["OpenSKP"]
    assert not missing, f"strings in source missing from {ts_path}: {sorted(missing)}"
    assert not extra, f"stale strings in {ts_path} not in source: {sorted(extra)}"
    print(f"check_ts_catalog_matches_source: OK ({len(ts_entries['OpenSKP'])} strings in OpenSKP.ts)", flush=True)
    return ts_entries["OpenSKP"]


def _skp_roundtrip_fingerprint(skp_path):
    import openskp

    model = openskp.SkpFile.open(skp_path).parse()
    defs = sorted(
        (
            d.name,
            len(d.faces),
            sum(1 for f in d.faces.values() if getattr(f, "hidden", False)),
            len(d.instances),
        )
        for d in model.definitions.values()
    )
    root_faces = len(model.root.faces)
    root_hidden_faces = sum(1 for f in model.root.faces.values() if getattr(f, "hidden", False))
    root_insts = sorted(
        (
            inst.name or "",
            model.definitions[inst.ref_idx].name if inst.ref_idx in model.definitions else "",
            inst.layer or "Layer0",
            bool(getattr(inst, "hidden", False)),
        )
        for inst in model.root.instances
    )
    layers = sorted((layer.name, bool(layer.hidden)) for layer in model.layers)
    mats = []
    for mat in model.materials:
        tex_digest = None
        if mat.texture is not None and getattr(mat.texture, "data", None):
            tex_digest = hashlib.sha256(mat.texture.data).hexdigest()
        mats.append((mat.name, tuple(mat.color), round(float(mat.transparency), 4), tex_digest))
    mats.sort()
    return {
        "defs": defs,
        "root_faces": root_faces,
        "root_hidden_faces": root_hidden_faces,
        "root_insts": root_insts,
        "layers": layers,
        "mats": mats,
    }


def _import_save_reopen_export(skp_path, tmpdir, tag, merge, textures, annotations):
    import FreeCAD as App
    from freecad.openskp_importer import exporter, importer

    fcstd_path = os.path.join(tmpdir, f"{tag}.FCStd")
    out_skp = os.path.join(tmpdir, f"{tag}.skp")

    doc = App.newDocument(f"tr_{tag}")
    doc.UndoMode = 1
    try:
        importer.import_skp(skp_path, doc, merge=merge, textures=textures, annotations=annotations)
        undo_names = list(doc.UndoNames)
        labels = [(o.Name, o.Label, o.TypeId) for o in doc.Objects]
        doc.recompute()
        doc.saveAs(fcstd_path)
    finally:
        App.closeDocument(doc.Name)

    doc2 = App.openDocument(fcstd_path)
    try:
        exporter.export(list(doc2.Objects), out_skp)
    finally:
        App.closeDocument(doc2.Name)

    return _skp_roundtrip_fingerprint(out_skp), labels, undo_names, fcstd_path


def _main():
    import FreeCAD as App
    from PySide import QtCore
    from freecad.openskp_importer import exporter, importer, preferences

    # Headless freecadcmd does not create a QCoreApplication on its own, which
    # App.Qt.installTranslator() requires in order to register a QTranslator.
    _qapp = QtCore.QCoreApplication.instance()
    if _qapp is None:
        _qapp = QtCore.QCoreApplication([])

    sources = check_ts_catalog_matches_source()
    with tempfile.TemporaryDirectory() as tmpdir:
        qm_path = os.path.join(tmpdir, "OpenSKP_zz.qm")
        entries = [("OpenSKP", s, f"[ZZ] {s}") for s in sorted(sources)]
        _harness.compile_test_qm(entries, qm_path)

        # 1. Verify runtime translations for preferences, progress, undo, and tree labels.
        App.Qt.removeTranslators()
        assert App.Qt.installTranslator(qm_path), f"App.Qt.installTranslator failed for {qm_path}"
        try:
            for _val, text in preferences.MERGE_CHOICES:
                assert App.Qt.translate("OpenSKP", text) == f"[ZZ] {text}", text
            for _name, label, _default, text in importer.IMPORT_PREFERENCES:
                assert App.Qt.translate("OpenSKP", label) == f"[ZZ] {label}", label
                assert App.Qt.translate("OpenSKP", text) == f"[ZZ] {text}", text
            assert App.Qt.translate("OpenSKP", "Building SketchUp geometry...") == "[ZZ] Building SketchUp geometry..."
            assert App.Qt.translate("OpenSKP", "SketchUp textures") == "[ZZ] SketchUp textures"
            assert App.Qt.translate("OpenSKP", "SketchUp components") == "[ZZ] SketchUp components"
            assert App.Qt.translate("OpenSKP", "Annotations") == "[ZZ] Annotations"
            assert (
                App.Qt.translate("OpenSKP", "SketchUp import preferences")
                == "[ZZ] SketchUp import preferences"
            )
            print("check_runtime_translation_strings: OK (preferences, progress, dialog, tree strings)", flush=True)
        finally:
            App.Qt.removeTranslators()

        # 2. Import -> save -> reopen -> export round-trip parity (English vs [ZZ] test language)
        cases = (
            ("hidden_hier", os.path.join(HERE, "fixtures", "hidden_in_sketchup_2021.skp"), False, False, False),
            ("hidden_merged", os.path.join(HERE, "fixtures", "hidden_in_sketchup_2021.skp"), True, False, False),
            ("annot_hier", os.path.join(HERE, "fixtures", "annotations_2017.skp"), False, False, True),
            ("annot_merged", os.path.join(HERE, "fixtures", "annotations_2017.skp"), True, False, True),
            ("garden_tex", os.path.join(REPO, "docs", "samples", "garden_studio.skp"), False, True, True),
        )
        en_fcstds = {}
        for case_name, skp_path, merge, textures, annotations in cases:
            assert os.path.isfile(skp_path), f"missing {skp_path}"
            App.Qt.removeTranslators()
            en_fp, en_labels, en_undos, en_fcstd = _import_save_reopen_export(
                skp_path, tmpdir, f"{case_name}_en", merge, textures, annotations
            )
            en_fcstds[case_name] = (en_fcstd, en_fp)

            assert App.Qt.installTranslator(qm_path)
            try:
                zz_fp, zz_labels, zz_undos, _zz_fcstd = _import_save_reopen_export(
                    skp_path, tmpdir, f"{case_name}_zz", merge, textures, annotations
                )
            finally:
                App.Qt.removeTranslators()

            assert "[ZZ] Import SketchUp" in zz_undos, (case_name, zz_undos)
            assert "Import SketchUp" in en_undos, (case_name, en_undos)

            zz_by_name = {name: lbl for name, lbl, _tid in zz_labels}
            if case_name == "hidden_hier":
                assert zz_by_name["SketchUpComponents"] == "[ZZ] SketchUp components", zz_by_name
                assert any(lbl.startswith("[ZZ] ") and "(hidden in SketchUp)" in lbl for lbl in zz_by_name.values()), (
                    zz_by_name
                )
            elif case_name == "hidden_merged":
                assert any(lbl == "[ZZ] Layer0 (hidden in SketchUp)" for lbl in zz_by_name.values()), zz_by_name
            elif case_name == "annot_hier":
                assert any(lbl == "[ZZ] Annotations" for lbl in zz_by_name.values()), zz_by_name
            elif case_name == "annot_merged":
                assert any(lbl == "[ZZ] Annotations" for lbl in zz_by_name.values()), zz_by_name
                assert any(lbl == "[ZZ] Annotations (Framing)" for lbl in zz_by_name.values()), zz_by_name
            elif case_name == "garden_tex":
                assert zz_by_name["SketchUpComponents"] == "[ZZ] SketchUp components", zz_by_name
                assert zz_by_name["OpenSKPTextures"] == "[ZZ] SketchUp textures", zz_by_name
                assert any(lbl.startswith("[ZZ] ") and lbl.endswith(" geometry") for lbl in zz_by_name.values()), (
                    zz_by_name
                )

            assert zz_fp == en_fp, f"{case_name}: translated round trip differed from English:\nZZ={zz_fp}\nEN={en_fp}"
            print(f"check_roundtrip ({case_name}): OK (tree labels translated, exported .skp identical)", flush=True)

        # 3. Cross-locale compatibility: English-saved .FCStd (0.6.0/0.7.0 style) opens,
        #    re-saves, and exports identically while the [ZZ] test language is active.
        assert App.Qt.installTranslator(qm_path)
        try:
            for case_name in ("hidden_hier", "garden_tex"):
                en_fcstd, want_fp = en_fcstds[case_name]
                resaved = os.path.join(tmpdir, f"{case_name}_cross_resaved.FCStd")
                out_skp = os.path.join(tmpdir, f"{case_name}_cross.skp")
                d = App.openDocument(en_fcstd)
                try:
                    d.saveAs(resaved)
                finally:
                    App.closeDocument(d.Name)
                d2 = App.openDocument(resaved)
                try:
                    exporter.export(list(d2.Objects), out_skp)
                finally:
                    App.closeDocument(d2.Name)
                got_fp = _skp_roundtrip_fingerprint(out_skp)
                assert got_fp == want_fp, f"cross-locale {case_name} mismatch:\n{got_fp}\nvs\n{want_fp}"
            print("check_cross_locale_reopen_export: OK (English .FCStd opens/saves/exports identically under [ZZ])", flush=True)
        finally:
            App.Qt.removeTranslators()


_harness.run(_main)
