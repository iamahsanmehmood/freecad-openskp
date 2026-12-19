# Contributing to OpenSKP Import/Export for FreeCAD

Thanks for considering a contribution. This is a focused Python addon under
`freecad/openskp_importer/` — the barrier to contributing should be low, and
this doc is scoped to match.

## Code of Conduct

This project follows the [Contributor Covenant v2.1](CODE_OF_CONDUCT.md).

## Getting set up

You need a real FreeCAD install (not just the `openskp` Python package) —
the importer/exporter is built against FreeCAD's own `Part`/`App` APIs and
can only be exercised inside FreeCAD's own Python environment.

```bash
git clone https://github.com/iamahsanmehmood/freecad-openskp.git
```

Copy (or symlink) the cloned folder into FreeCAD's `Mod/` directory as
`OpenSKP` so FreeCAD picks it up (`Help → About → "Report an
issue"` shows your `Mod/` path). Restart FreeCAD.

Install the runtime dependency (`openskp>=1.10.0`, which also brings in
`defusedxml` and `numpy`) into FreeCAD's Python environment:

```bash
pip install "openskp>=1.10.0"
```

(When installed through FreeCAD's Addon Manager, `package.xml` installs these
dependencies automatically. On Debian/Ubuntu system FreeCAD packages, you can
also install `sudo apt install python3-defusedxml`.)

## Running tests

The FreeCAD test files run under FreeCAD's own headless interpreter:

```bash
freecadcmd tests/test_dependencies.py
freecadcmd tests/test_namespace.py
freecadcmd tests/test_import.py
freecadcmd tests/test_export.py
freecadcmd tests/test_nonplanar.py
freecadcmd tests/test_hierarchy.py
freecadcmd tests/test_solids.py
freecadcmd tests/test_assemblies.py
freecadcmd tests/test_curved_surfaces.py
```

`tests/gui_hierarchy.py` checks the component hierarchy in FreeCAD's real
GUI (what the 3D view draws). It needs a display; CI runs it under a
virtual one and uploads pictures of the window:

```bash
GUI_OUT=gui-out GUI_TESTS_DIR="$PWD/tests" FreeCAD tests/gui_hierarchy.py
```

`tests/test_registration.py` checks something the others cannot: that FreeCAD
registers the `.skp` import/export types by itself when it starts. It needs a
fresh FreeCAD process with the add-on installed in a scratch user data
directory, so it is run like this (CI does the same):

```bash
export FREECAD_USER_DATA="$(mktemp -d)"
mkdir -p "$FREECAD_USER_DATA/Mod/OpenSKP"
git archive HEAD | tar -x -C "$FREECAD_USER_DATA/Mod/OpenSKP"
freecadcmd tests/test_registration.py
```

Note: `freecadcmd` sets `__name__` to the *filename*, not `"__main__"` —
these test files run unconditionally at module level for this reason
rather than relying on an `if __name__ == "__main__":` guard, which would
silently never fire.

`tests/fixtures/` holds small, real `.skp` files (borrowed from OpenSKP's
own public test fixtures). If you add a new one, keep it small and make
sure you have the right to distribute it.

## Adding or updating translations

User-facing UI strings (the SketchUp preferences page, progress bar, undo
step names, dialog messages, and document tree labels) use Qt translations
under the `"OpenSKP"` context via `App.Qt.translate` /
`App.Qt.QT_TRANSLATE_NOOP`. Report-view log lines stay English.

The English source template lives at
`freecad/openskp_importer/resources/translations/OpenSKP.ts`, and
`freecad/openskp_importer/init_gui.py` registers that directory with
`FreeCADGui.addLanguagePath(...)` and `FreeCADGui.updateLocale()` at startup.

Please contribute human translations only — do not submit machine-translated
files.

1. **Refresh the source template** (after adding or changing UI strings, using
   Qt 6 `lupdate`):
   ```bash
   lupdate freecad/openskp_importer/*.py -ts freecad/openskp_importer/resources/translations/OpenSKP.ts
   ```
2. **Add a language**: copy `OpenSKP.ts` to `OpenSKP_<locale>.ts` using
   FreeCAD's locale naming (for example `OpenSKP_de.ts`, `OpenSKP_fr.ts`, or
   `OpenSKP_pt-BR.ts`) and translate the strings in Qt Linguist (keeping
   `{placeholders}` such as `{name}`, `{tag}`, `{distance}`, `{default}`,
   `{parameter}`, and `{detail}` intact).
3. **Compile the binary `.qm` file** with Qt 6 `lrelease`:
   ```bash
   lrelease freecad/openskp_importer/resources/translations/OpenSKP_<locale>.ts
   ```
4. **Verify and submit**: run `freecadcmd tests/test_translations.py` (which
   checks that `OpenSKP.ts` matches every `translate`/`QT_TRANSLATE_NOOP`
   literal in the package and that translated imports round-trip identically to
   English), and include both `OpenSKP_<locale>.ts` and `OpenSKP_<locale>.qm`
   in your pull request.

## Making changes

### Branch naming

| Type | Format | Example |
|:-----|:-------|:--------|
| Feature | `feat/short-description` | `feat/carry-over-materials` |
| Bug fix | `fix/short-description` | `fix/hole-winding-fallback` |
| Docs | `docs/short-description` | `docs/clarify-mod-folder-path` |

### Commit messages

Follow [Conventional Commits](https://www.conventionalcommits.org/):
`type(scope): short description`, e.g. `fix: cache unique-definition
shapes instead of rebuilding per placement`.

## Pull requests

1. Fork the repo, branch from `main`.
2. Run both test files against the fixtures and, where the change touches
   the import or export path, against a real `.skp` file of your own —
   numbers (face counts, timings) in the PR description are far more
   useful than "works for me."
3. Update the README if the change affects what's supported or verified —
   this project is deliberately honest about what's *not* yet done
   (materials/layers aren't carried over either direction, for instance);
   don't let that drift out of date.
4. Open a PR using the [template](.github/PULL_REQUEST_TEMPLATE.md).

## Raising the minimum openskp version

FreeCAD's Addon Manager does not install the newest openskp. It installs the
exact version pinned in FreeCAD/Addons'
[`Data/Python/<version>/constraints.txt`](https://github.com/FreeCAD/Addons/tree/main/Data/Python),
whatever `package.xml` asks for, and a bot raises that pin about once a week.
So never raise `MIN_OPENSKP_VERSION` (and `version_gte` in `package.xml`)
above that pin: the add-on would stop working for every Addon Manager user.
After an openskp release, wait until the pin has moved.
`python tools/check_openskp_pin.py` checks it, and CI runs it on every PR.

## Reporting bugs / suggesting features

Use the [Bug Report](.github/ISSUE_TEMPLATE/bug_report.md) or
[Feature Request](.github/ISSUE_TEMPLATE/feature_request.md) templates.
For a bug, attaching the `.skp` file that triggers it (or a minimal one
that reproduces it) is the single biggest time-saver.

## Scope

Import/export of geometry, built on OpenSKP. Anything about the
underlying `.skp` format itself (a parsing gap, a new attribute type, a
new export format) belongs in the
[OpenSKP repo](https://github.com/iamahsanmehmood/openskp), not here —
this addon is a thin FreeCAD-specific bridge on top of it, kept
intentionally independent so it stays usable outside of any one BIM
workflow (see the [discussion](https://github.com/IfcOpenShell/IfcOpenShell/issues/9481)
that shaped that call).

Thanks for helping make this better.
