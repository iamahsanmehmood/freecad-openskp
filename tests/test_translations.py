"""Run with FreeCAD's own headless interpreter:

    freecadcmd tests/test_translations.py

Verifies FreeCAD Addon Index review item M4 (Qt translations):
1. ``freecad/openskp_importer/resources/translations/OpenSKP.ts`` parses as valid
   Qt Linguist 2.1 XML, contains only unfinished template entries (no machine
   translations), and matches 100% of ``translate("OpenSKP", ...)`` and
   ``QT_TRANSLATE_NOOP("OpenSKP", ...)`` source literals in the package.
2. Every ``OpenSKP*.ts`` file in ``freecad/openskp_importer/resources/translations/``
   preserves the exact ``{placeholders}`` of each source string in every finished
   translation (verified against both valid and intentionally broken samples so a
   translated placeholder like ``{nombre}`` instead of ``{name}`` cannot crash
   ``.format()`` during import).
3. With a temporary test-language ``.qm`` file compiled from ``OpenSKP.ts`` and
   loaded via ``App.Qt.installTranslator()``, preferences texts, progress bar
   text, undo labels, and document tree labels (``SketchUp textures``,
   ``SketchUp components``, ``Annotations``, ``(hidden in SketchUp)``,
   ``geometry``) all change to the loaded language.
4. Importing, saving ``.FCStd``, reopening, and exporting ``.skp`` with the test
   language loaded produces the exact same exported ``.skp`` result (definitions,
   instances, faces, hidden faces, tags, materials, texture blobs) as in English,
   and an English-saved ``.FCStd`` (0.6.0 / 0.7.0 style) opens, re-saves, and
   exports identically while the test language is active.
"""
import ast
import glob
import hashlib
import os
import string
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


def _extract_format_placeholders(text):
    """Returns the set of ``(field_name, format_spec, conversion)`` placeholders in a
    Python ``str.format()`` template, raising ``ValueError`` on malformed braces."""
    placeholders = set()
    for _literal, field_name, format_spec, conversion in string.Formatter().parse(text):
        if field_name is not None:
            placeholders.add((field_name, format_spec or "", conversion))
    return placeholders


def _format_placeholder_label(ph):
    field_name, format_spec, conversion = ph
    out = field_name
    if conversion is not None:
        out += f"!{conversion}"
    if format_spec:
        out += f":{format_spec}"
    return "{" + out + "}"


def check_ts_file_placeholders(ts_path):
    """Checks one Qt ``.ts`` file: every finished translation must use the exact same
    ``{placeholders}`` as its ``<source>`` text. Returns a list of error messages."""
    import defusedxml.ElementTree as ET

    root = ET.parse(ts_path).getroot()
    assert root.tag == "TS", f"{ts_path}: unexpected root tag {root.tag!r}"
    fname = os.path.basename(ts_path)
    errors = []
    for ctx_el in root.findall("context"):
        for msg_el in ctx_el.findall("message"):
            src = msg_el.findtext("source") or ""
            tr_el = msg_el.find("translation")
            if tr_el is None:
                continue
            tr_type = tr_el.attrib.get("type", "")
            if tr_type in ("unfinished", "vanished", "obsolete"):
                continue
            try:
                src_ph = _extract_format_placeholders(src)
            except ValueError as exc:
                errors.append(f"{fname}: invalid source format string {src!r}: {exc}")
                continue
            numerus_els = tr_el.findall("numerusform")
            tr_texts = [el.text or "" for el in numerus_els] if numerus_els else [tr_el.text or ""]
            for tr_text in tr_texts:
                try:
                    tr_ph = _extract_format_placeholders(tr_text)
                except ValueError as exc:
                    errors.append(
                        f"{fname}: malformed format braces in translation {tr_text!r} for source {src!r}: {exc}"
                    )
                    continue
                if tr_ph != src_ph:
                    want = sorted(_format_placeholder_label(p) for p in src_ph)
                    got = sorted(_format_placeholder_label(p) for p in tr_ph)
                    errors.append(
                        f"{fname}: placeholder mismatch for source {src!r} -> {tr_text!r}: "
                        f"expected {want}, got {got}"
                    )
    return errors


def check_all_ts_placeholders(translations_dir):
    """Validates every ``OpenSKP*.ts`` file in ``translations_dir``."""
    ts_files = sorted(glob.glob(os.path.join(translations_dir, "OpenSKP*.ts")))
    assert ts_files, f"no OpenSKP*.ts files found in {translations_dir}"
    errors = []
    for ts_path in ts_files:
        errors.extend(check_ts_file_placeholders(ts_path))
    assert not errors, "Translation placeholder check failed:\n" + "\n".join(errors)
    return ts_files


def check_ts_placeholders_rejects_bad_samples():
    """Proves ``check_all_ts_placeholders`` accepts valid translations (including
    reordered placeholders and unfinished entries) and rejects bad placeholders."""
    def _write_sample(directory, name, body):
        path = os.path.join(directory, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(
                '<?xml version="1.0" encoding="utf-8"?>\n'
                "<!DOCTYPE TS>\n"
                '<TS version="2.1">\n'
                "<context>\n"
                "    <name>OpenSKP</name>\n"
                f"{body}\n"
                "</context>\n"
                "</TS>\n"
            )
        return path

    with tempfile.TemporaryDirectory() as tmpdir:
        good_dir = os.path.join(tmpdir, "good")
        os.makedirs(good_dir)
        _write_sample(
            good_dir,
            "OpenSKP_es.ts",
            """
    <message>
        <source>{name} (hidden in SketchUp)</source>
        <translation>{name} (oculto en SketchUp)</translation>
    </message>
    <message>
        <source>{description} Default: {default}. Parameter {parameter}.</source>
        <translation>Parametro {parameter} (predeterminado: {default}): {description}</translation>
    </message>
    <message>
        <source>Annotations</source>
        <translation>Anotaciones</translation>
    </message>
    <message>
        <source>Annotations ({tag})</source>
        <translation type="unfinished"></translation>
    </message>
            """,
        )
        checked = check_all_ts_placeholders(good_dir)
        assert len(checked) == 1, checked

        bad_cases = (
            (
                "renamed_placeholder",
                """
    <message>
        <source>{name} (hidden in SketchUp)</source>
        <translation>{nombre} (oculto en SketchUp)</translation>
    </message>
                """,
                ("{nombre}", "{name}"),
            ),
            (
                "missing_placeholder",
                """
    <message>
        <source>Annotations ({tag})</source>
        <translation>Anotaciones</translation>
    </message>
                """,
                ("{tag}",),
            ),
            (
                "extra_placeholder",
                """
    <message>
        <source>Annotations</source>
        <translation>Anotaciones ({extra})</translation>
    </message>
                """,
                ("{extra}",),
            ),
            (
                "positional_placeholder",
                """
    <message>
        <source>{name} (hidden in SketchUp)</source>
        <translation>{} (oculto en SketchUp)</translation>
    </message>
                """,
                ("{}", "{name}"),
            ),
            (
                "malformed_brace",
                """
    <message>
        <source>{name} (hidden in SketchUp)</source>
        <translation>{name (oculto en SketchUp)</translation>
    </message>
                """,
                ("malformed format braces",),
            ),
            (
                "bad_plural_numerusform",
                """
    <message numerus="yes">
        <source>{name} (hidden in SketchUp)</source>
        <translation>
            <numerusform>{name} (oculto)</numerusform>
            <numerusform>{nombre} (ocultos)</numerusform>
        </translation>
    </message>
                """,
                ("{nombre}", "{name}"),
            ),
        )
        for case_name, body, expected_tokens in bad_cases:
            bad_dir = os.path.join(tmpdir, case_name)
            os.makedirs(bad_dir)
            _write_sample(bad_dir, "OpenSKP_bad.ts", body)
            try:
                check_all_ts_placeholders(bad_dir)
            except AssertionError as exc:
                msg = str(exc)
                for tok in expected_tokens:
                    assert tok in msg, f"{case_name}: expected {tok!r} in error message, got: {msg}"
            else:
                raise AssertionError(f"{case_name}: bad sample unexpectedly passed placeholder validation")
    print(
        f"check_ts_placeholders_rejects_bad_samples: OK (valid sample accepted; {len(bad_cases)} bad samples rejected)",
        flush=True,
    )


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
    translations_dir = os.path.join(REPO, "freecad", "openskp_importer", "resources", "translations")
    checked_ts = check_all_ts_placeholders(translations_dir)
    print(f"check_all_ts_placeholders: OK ({len(checked_ts)} OpenSKP*.ts file(s) checked)", flush=True)
    check_ts_placeholders_rejects_bad_samples()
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
