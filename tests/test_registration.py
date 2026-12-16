"""Run with FreeCAD's own headless interpreter, in a FRESH process whose user data
directory holds an installed copy of this add-on:

    FREECAD_USER_DATA=/some/dir freecadcmd tests/test_registration.py

(with the add-on's files copied to /some/dir/Mod/OpenSKP; the CI step does exactly
that, see .github/workflows/ci.yml).

The other test files call the importer directly, so they cannot tell whether FreeCAD
registers the SketchUp import/export types by itself at startup. That registration is
FreeCAD's job, done while it starts and from the files of the installed add-on, so it
can only be checked by starting FreeCAD with the add-on installed and asking what it
registered. This is the check that was missing when package.xml changed from
``<workbench>`` to ``<other>``: FreeCAD runs a top-level ``Init.py`` only for
``<workbench>`` entries, so the types silently stopped being registered (#14) while
every other test stayed green.
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _harness  # noqa: E402  - freecadcmd exits 0 on a failing script; see tests/_harness.py

_MANIFEST_NS = "https://wiki.freecad.org/Package_Metadata"
_DISALLOWED_NAME_CHARS = set('/\\?%*:|"<>')


def check_manifest_and_layout(addon_dir: str) -> None:
    """Validate package.xml and directory layout against FreeCAD Addon Index rules (#32)."""
    import defusedxml.ElementTree as ET

    manifest_path = os.path.join(addon_dir, "package.xml")
    assert os.path.isfile(manifest_path), f"missing {manifest_path}"
    root = ET.parse(manifest_path).getroot()
    assert root.tag == f"{{{_MANIFEST_NS}}}package", f"unexpected root tag {root.tag!r}"
    assert root.attrib.get("format") == "1", f"unexpected format={root.attrib.get('format')!r}"

    def find_one(tag: str):
        el = root.find(f"{{{_MANIFEST_NS}}}{tag}")
        assert el is not None and (el.text or "").strip(), f"missing <{tag}> in package.xml"
        return el

    name = find_one("name").text.strip()
    bad_chars = _DISALLOWED_NAME_CHARS.intersection(name)
    assert not bad_chars, f"<name>{name!r}</name> contains disallowed filename chars {sorted(bad_chars)}"
    assert not any(c.isspace() for c in name), f"<name>{name!r}</name> must not contain spaces"
    assert name == "OpenSKP", f"expected <name>OpenSKP</name>, got {name!r}"

    version = find_one("version").text.strip()
    assert re.match(r"^\d+\.\d+\.\d+", version), f"invalid semver <version>{version!r}</version>"
    date_str = find_one("date").text.strip()
    assert re.match(r"^\d{4}[-.]\d{2}[-.]\d{2}$", date_str), f"invalid <date>{date_str!r}</date>"

    changelog_path = os.path.join(addon_dir, "CHANGELOG.md")
    assert os.path.isfile(changelog_path), f"missing {changelog_path}"
    with open(changelog_path, encoding="utf-8") as fh:
        changelog_text = fh.read()
    m_rel = re.search(r"^##\s+\[(\d+\.\d+\.\d+[^\]]*)\]\s*-\s*(\d{4}-\d{2}-\d{2})\s*$", changelog_text, re.M)
    assert m_rel is not None, "no released version heading '## [X.Y.Z] - YYYY-MM-DD' found in CHANGELOG.md"
    assert version == m_rel.group(1), (
        f"package.xml <version>{version}</version> does not match newest CHANGELOG.md release {m_rel.group(1)!r}"
    )
    assert date_str == m_rel.group(2), (
        f"package.xml <date>{date_str}</date> does not match newest CHANGELOG.md release date {m_rel.group(2)!r}"
    )
    find_one("description")

    maint = find_one("maintainer")
    assert "@" in maint.attrib.get("email", ""), "missing maintainer email attribute"
    find_one("author")

    lic = find_one("license")
    assert lic.text.strip() == "MIT", f"expected SPDX 'MIT', got {lic.text!r}"
    lic_file = lic.attrib.get("file", "")
    assert lic_file and os.path.isfile(os.path.join(addon_dir, lic_file)), (
        f"missing license file {lic_file!r}"
    )
    assert not os.path.exists(os.path.join(addon_dir, "vendor")), (
        "addon must depend on PyPI openskp rather than vendoring vendor/"
    )

    urls = {u.attrib.get("type"): u for u in root.findall(f"{{{_MANIFEST_NS}}}url")}
    assert "repository" in urls and urls["repository"].attrib.get("branch") == "main", (
        "missing <url type='repository' branch='main'>"
    )
    assert "bugtracker" in urls, "missing <url type='bugtracker'>"
    assert "readme" in urls, "missing <url type='readme'>"
    readme_url = (urls["readme"].text or "").strip()
    assert "/raw/" in readme_url and "/blob/" not in readme_url, (
        f"<url type='readme'> must point to raw Markdown, got {readme_url!r}"
    )

    icon_rel = find_one("icon").text.strip()
    icon_path = os.path.join(addon_dir, *icon_rel.split("/"))
    assert os.path.isfile(icon_path), f"missing icon {icon_rel!r}"
    assert icon_path.lower().endswith((".svg", ".svgz")), (
        f"Addon Index static analyzer expects a scalable SVG icon, got {icon_rel!r}"
    )
    assert os.path.getsize(icon_path) <= 16 * 1024, f"icon {icon_rel!r} exceeds 16 KiB"
    assert not os.path.exists(os.path.join(addon_dir, "icon.png")), (
        "unreferenced root icon.png should not exist alongside icon.svg"
    )

    assert find_one("freecadmin").text.strip() == "1.1.0"
    assert find_one("pythonmin").text.strip() == "3.11"

    dep_elements = {
        (d.attrib.get("type", "automatic"), (d.text or "").strip()): d
        for d in root.findall(f"{{{_MANIFEST_NS}}}depend")
    }
    assert ("internal", "part") in dep_elements, f"missing internal part dependency: {dep_elements}"
    assert ("python", "openskp") in dep_elements, f"missing openskp dependency: {dep_elements}"
    assert dep_elements[("python", "openskp")].attrib.get("version_gte") == "1.10.0", (
        f"expected openskp version_gte='1.10.0', got {dep_elements[('python', 'openskp')].attrib!r}"
    )
    assert ("python", "defusedxml") in dep_elements, f"missing defusedxml dependency: {dep_elements}"
    assert ("python", "numpy") in dep_elements, f"missing numpy dependency: {dep_elements}"

    content = root.find(f"{{{_MANIFEST_NS}}}content")
    assert content is not None, "missing <content> element"
    other = content.find(f"{{{_MANIFEST_NS}}}other")
    assert other is not None, "expected <other /> content item for Addon Manager 'Other' category"
    assert other.find(f"{{{_MANIFEST_NS}}}subdirectory") is None, (
        "<other> must not declare legacy <subdirectory> for a namespaced package"
    )
    assert other.find(f"{{{_MANIFEST_NS}}}name") is None, (
        "<other> must not repeat a redundant <name>"
    )
    assert content.find(f"{{{_MANIFEST_NS}}}workbench") is None, "unexpected <workbench> content item"

    # Layout rules (FreeCAD/Addon-Reports check_layout.py + #14, H1/M3):
    # - freecad/ must be a PEP 420 namespace package (no freecad/__init__.py: L002)
    # - no __init__.py at repository root (L001)
    # - no top-level Init.py / InitGui.py dependency
    # - core modules live under freecad/openskp_importer/
    for rel in (
        ("freecad", "openskp_importer", "init.py"),
        ("freecad", "openskp_importer", "init_gui.py"),
        ("freecad", "openskp_importer", "preferences.py"),
        ("freecad", "openskp_importer", "importer.py"),
        ("freecad", "openskp_importer", "exporter.py"),
        ("freecad", "openskp_importer", "textures.py"),
        ("freecad", "openskp_importer", "view_providers.py"),
        ("freecad", "openskp_importer", "resources", "translations", "OpenSKP.ts"),
        ("importSKP.py",),
    ):
        assert os.path.isfile(os.path.join(addon_dir, *rel)), f"missing {'/'.join(rel)}"
    assert not os.path.exists(os.path.join(addon_dir, "freecad", "__init__.py")), (
        "freecad/ namespace root must not contain __init__.py (L002)"
    )
    assert not os.path.exists(os.path.join(addon_dir, "__init__.py")), (
        "addon root must not contain __init__.py (L001)"
    )
    assert not os.path.exists(os.path.join(addon_dir, "Init.py")), (
        "addon must not rely on a top-level Init.py (#14)"
    )
    assert not os.path.exists(os.path.join(addon_dir, "InitGui.py")), (
        "addon has no workbench GUI and must not carry a top-level InitGui.py"
    )
    print("registration: package.xml manifest and Addon Index layout checks - OK")


def main():
    import FreeCAD

    user_data = os.environ.get("FREECAD_USER_DATA")
    assert user_data, (
        "set FREECAD_USER_DATA to a scratch directory that holds the add-on in Mod/<name>: "
        "without it this would test whatever happens to be installed on this machine"
    )
    mod = os.path.join(os.path.abspath(FreeCAD.getUserAppDataDir()), "Mod")
    assert os.path.abspath(user_data) == os.path.abspath(FreeCAD.getUserAppDataDir()), (
        f"FreeCAD is using {FreeCAD.getUserAppDataDir()!r}, not FREECAD_USER_DATA={user_data!r}"
    )
    addon_dir = os.path.join(mod, "OpenSKP")
    assert os.path.isfile(os.path.join(addon_dir, "package.xml")), (
        f"the add-on is not installed in {mod}"
    )
    check_manifest_and_layout(addon_dir)

    meta = FreeCAD.Metadata(os.path.join(addon_dir, "package.xml"))
    assert meta.Name == "OpenSKP", f"FreeCAD.Metadata.Name={meta.Name!r}"
    assert "other" in meta.Content and len(meta.Content["other"]) == 1, meta.Content
    assert not str(meta.Content["other"][0].Subdirectory), meta.Content["other"][0].Subdirectory

    import importlib

    for kind, registered, expected_mod in (
        ("import", FreeCAD.getImportType("skp"), "freecad.openskp_importer.importer"),
        ("export", FreeCAD.getExportType("skp"), "freecad.openskp_importer.exporter"),
    ):
        assert expected_mod in registered, (
            f".skp {kind} is not registered as {expected_mod!r} at startup: FreeCAD offers {registered!r}"
        )
        assert "importSKP" not in registered, (
            f"legacy root module 'importSKP' should no longer be registered for .skp {kind}: {registered!r}"
        )

    # Registered modules must come from the installed add-on's namespace package
    # and never import GUI/Coin view_providers in console mode.
    importer_mod = importlib.import_module("freecad.openskp_importer.importer")
    exporter_mod = importlib.import_module("freecad.openskp_importer.exporter")
    assert "freecad.openskp_importer.view_providers" not in sys.modules, (
        "console import of importer/exporter must never import Coin view_providers"
    )
    assert "pivy" not in sys.modules, "console import of importer/exporter must never import pivy"

    installed_imp = os.path.abspath(os.path.join(addon_dir, "freecad", "openskp_importer", "importer.py"))
    installed_exp = os.path.abspath(os.path.join(addon_dir, "freecad", "openskp_importer", "exporter.py"))
    assert os.path.abspath(importer_mod.__file__) == installed_imp, (
        f"importer comes from {importer_mod.__file__!r}, not from {installed_imp!r}"
    )
    assert os.path.abspath(exporter_mod.__file__) == installed_exp, (
        f"exporter comes from {exporter_mod.__file__!r}, not from {installed_exp!r}"
    )
    assert callable(importer_mod.open) and callable(importer_mod.insert) and callable(exporter_mod.export)
    assert importer_mod.openskp is not None, "openskp failed to load from the Python environment"
    openskp_file = os.path.abspath(getattr(importer_mod.openskp, "__file__", "") or "")
    assert openskp_file and not openskp_file.startswith(os.path.abspath(addon_dir) + os.sep), (
        f"openskp should be imported from site-packages, not the addon directory: {openskp_file!r}"
    )

    # Legacy root shim importSKP.py must only re-export the 4 proxy classes and
    # keep view_providers unloaded in console mode.
    import importSKP

    installed_shim = os.path.abspath(os.path.join(addon_dir, "importSKP.py"))
    assert os.path.abspath(importSKP.__file__) == installed_shim, (
        f"importSKP shim comes from {importSKP.__file__!r}, not {installed_shim!r}"
    )
    assert set(importSKP.__all__) == {
        "_TexturedObjectProxy",
        "_TextureStoreProxy",
        "_TexturedViewProviderProxy",
        "_TextureStoreViewProviderProxy",
    }
    for removed_fn in ("open", "insert", "export", "import_skp"):
        assert not hasattr(importSKP, removed_fn), f"root importSKP shim must not expose {removed_fn}"
    assert "freecad.openskp_importer.view_providers" not in sys.modules, (
        "importing legacy importSKP shim in console mode must not import view_providers"
    )
    print("registration: namespaced .skp import/export registered at startup & console-safe - OK")


_harness.run(main)
