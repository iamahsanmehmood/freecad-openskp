# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Add Qt translation support (FreeCAD/Addons#216 M4): register `freecad/openskp_importer/resources/translations` via `FreeCADGui.addLanguagePath` / `FreeCADGui.updateLocale` in `init_gui.py`, wrap preferences page strings, `IMPORT_PREFERENCES` labels/descriptions, progress bar text, undo step names, dialog messages, and document tree labels (`SketchUp textures`, `SketchUp components`, `Annotations`, `(hidden in SketchUp)`, etc.) in `App.Qt.translate` / `App.Qt.QT_TRANSLATE_NOOP` under the `"OpenSKP"` context (keeping Report-view logs English), ship the `OpenSKP.ts` source template, document how to contribute translations in `CONTRIBUTING.md`, and add headless and GUI tests verifying translated UI/tree labels and round-trip parity with English.

### Changed

- Loose lines hidden in SketchUp (Edit > Hide) import hidden, in the "(hidden in SketchUp)" object that already holds hidden faces; they used to show among the visible lines.
- Require `openskp>=1.10.0` (was `>=1.8.0`). Dimensions of 2020 and earlier files attached to something inside a component are imported instead of being skipped; SketchUp 2025 materials that share one picture show it, where some showed a bump map as their colour; and more files open (SketchUp 3, 4 and 5 files with component thumbnails, older files with images from before 2014).
- Address the remaining FreeCAD Addon Index review items (FreeCAD/Addons#216): rename `<name>` in `package.xml` from `OpenSKP Import-Export` to `OpenSKP` (keeping the `BaseApp/Preferences/Mod/OpenSKP` parameter path unchanged), simplify `<content>` to bare `<other />` (dropping the redundant `<name>` and legacy `<subdirectory>./</subdirectory>` while preserving Addon Manager's "Other" category filter), make `OpenSKPPreferencesPage.saveSettings()` all-or-nothing with full rollback and visible error reporting, exclude `docs/` from the release zip in `release.yml` (and rename its top-level folder from `OpenSKPImporter/` to `OpenSKP/`), and remove the unreferenced root `icon.png`. **Manual-install upgrade note:** if you installed an earlier release by hand, delete the old `Mod/OpenSKPImporter` folder first; your settings are kept. Addon Manager installs are not affected.

## [0.7.0] - 2026-12-14

- chore: address FreeCAD Addon Index LOW review items — bump `<pythonmin>` to `3.11` in `package.xml`, add `pyproject.toml` ruff config (`F`, `E722`, `B`, `S`) plus CI lint and `package.xml`-vs-`CHANGELOG.md` version/date checks, switch `insert()` to `App.setActiveDocument(doc.Name)`, drop the PySide Qt5 fallback in `preferences.py`, route all `print()` progress/summary output through `App.Console`, log instead of silently swallowing exceptions in `try`/`except` blocks, add `strict=True` to matched-length `zip()` calls, and document the save-time `"Flat Lines"` display-mode switch (#68)
- fix(import): skip touching Draft's working plane in `_aligned_working_plane` when running headlessly or with no active 3D view so `App.draft_working_planes` and `App.DraftWorkingPlane` stay untouched; wait for each new document's active 3D view and read the plane back from that same view in the GUI working-plane check (#69)
- fix(import): align Draft's working plane to each dimension's own plane (`plane_n`) while calling `Draft.make_linear_dimension` (restoring the previous working plane afterwards) and project the dimension line strictly into `plane_n`, eliminating `Cannot normalize null vector` errors in `view_dimension.py` under non-XY, view-aligned, and skewed working planes (#56) (#67)
- fix(import): wrap SketchUp imports in a single `Import SketchUp` undo transaction (`openTransaction` / `commitTransaction`), abort the transaction on any mid-build error so no half-built objects stay behind, and parse before `App.newDocument()` in `open()` (closing the new document on build failure) so failed imports leave no empty document behind (#66)
- refactor: keep `_TexturedObjectProxy.execute()`, `_TextureStoreProxy.execute()`, and `_TextureStoreProxy.onChanged()` completely empty so recompute never creates objects, edits other objects, or touches ViewObjects; move cross-document paste resolution and GUI ViewProvider attachment into `_TextureDocumentObserver` (`slotCreatedObject` / `slotChangedObject`, queued via `QTimer.singleShot(0, ...)` in GUI and flushed on `slotRecomputedDocument` headlessly, wrapped in an undo transaction and clearing touched flags afterwards) and `onDocumentRestored` (#65)
- refactor: move the importer, exporter, texture store, and Coin3D ViewProviders into the `freecad.openskp_importer` namespace package (`importer.py`, `exporter.py`, `textures.py`, and GUI-only `view_providers.py`, never imported by console code), register `freecad.openskp_importer.importer` / `freecad.openskp_importer.exporter` in `init.py`, and keep a thin root `importSKP.py` shim re-exporting only the four legacy proxy classes so `.FCStd` documents saved by v0.6.0 continue to open (#64)
- chore: drop the vendored `vendor/openskp/` copy and depend on `openskp>=1.8.0` from PyPI in `package.xml` (alongside `defusedxml` and `numpy`), check the minimum `openskp` version and required dependencies at import with one clear error message instead of a traceback (#62), switch matrix/point transforms to public `openskp.transforms` and image format descriptions to a local helper, and document Addon Manager and manual dependency installation in the README (#63)
- feat(export): keep SketchUp material names and face-level tags through a round trip (#55). On import, each geometry object stores per-face SketchUp material names (`SketchUpFaceMaterials`), reference colours (`SketchUpFaceColors` on plain `Part::Feature` objects), and explicit face tags (`SketchUpFaceTags`, such as `"Glazing"` on window faces inside a component) in native `App::PropertyStringList` properties that survive saving and reopening `.FCStd` files and `MakeSolids` face sewing. On export, unchanged faces keep their original SketchUp material names (deduplicated across plain and textured objects, in both GUI and headless sessions) and write their own face tags back, while faces recoloured in FreeCAD (or created in FreeCAD) receive `Color_RRGGBB` materials. (#61)
- feat: a SketchUp page under Edit > Preferences > Import-Export with every import option and its default; it stores the same parameters as before (`BaseApp/Preferences/Mod/OpenSKP`), and only values that differ from their default (#57) (#60)
- fix(import): dimensions that run along the Draft working plane's axis (vertical ones, with the default plane) no longer make Draft print "Cannot normalize null vector" in the Python console while they are drawn (#56) (#59)
- fix(import): the per-face messages about triangulated and skipped faces are log messages now, not warnings, so they no longer fill the Report View; the summary at the end of the import still gives the totals (#58)
- fix(import): a hole wound the same way as its face's outer boundary (as some writers other than SketchUp save it) imported as an invalid face, drawn with the hole filled and the face around it missing; such holes are now turned round before the face is built, for straight-sided and circular holes alike (#54)
- docs: a new add-on icon, the OpenSKP logo drawn as a 1.5 KiB vector SVG (and a matching `icon.png`), and README pictures of import, the component tree and export, made from the sample model `docs/samples/garden_studio.skp` (#53)

## [0.6.0] - 2026-12-04

- feat(export): write SketchUp's Hide flag for faces, groups and components imported hidden in SketchUp and still hidden in FreeCAD (#50)
- fix(export): write curved faces of any kind (lofts, sweeps, the sides of a Pad from a spline sketch, filled faces) as triangles, as cylinders, cones, spheres and tori already were; they were left out of the file (#51)

## [0.5.0] - 2026-12-04

- chore: vendor openskp 1.8.0. Text labels with a leader are placed where SketchUp shows them (the leader is a vector from the anchor; labels that follow the view use the saved camera); exported files each get their own GUID and open with OpenSKP's start view; SketchUp 3 files open (#47)
- feat(import): faces, groups and components hidden in SketchUp (Edit > Hide) import as hidden objects in every layout, marked `SketchUpHidden`; nothing is left out (#48)

## [0.4.0] - 2026-11-26

- fix: fold the instance matrix's scale term into placements (#19)
- feat: import SketchUp's component hierarchy (#20)
- feat: option to make closed components solid (#23)
- feat: option to build composite components as Assemblies (#24)
- feat: true circles, arcs, cylinders and cones on import (#18, parts 1 and 2) (#25)
- feat: fit spherical surfaces as Part.Sphere on import (#18, part 3) (#27)
- feat(import): warn when a classic .skp file was read only in part (#33)
- perf(import): measure large-model hierarchy imports and warn at 1,000+ definitions (#34)
- chore: align package.xml and layout with FreeCAD Addon Index rules (#35)
- feat(export): preserve SketchUp component hierarchy on export (#36)
- feat(import): import large models in the merged layout automatically (#39)
- feat(import): import SketchUp texts and dimensions as Draft annotations (#40)
- feat(materials): import and export textured materials via selective FeaturePython and Coin3D (#30) (#43)
- chore: vendor openskp 1.7.0, enabling 2021+ texts and component dimensions, dimension offset vectors, classic leaderless texts, canonical component GUIDs, and public texture filename export
