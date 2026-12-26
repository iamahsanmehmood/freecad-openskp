# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

- refactor: the add-on uses only public openskp functions. It used to read textures, tags and dimensions through private ones, which a new openskp version could change without a release here. openskp has had the public ones since 1.10.0, which is already our minimum. In some SketchUp 2017 and 2018 files the direction of projected textures is now read; the old code found none and said nothing (openskp#896, FreeCAD/Addons#216)
- ci: the tests run with the oldest openskp we support, the version FreeCAD's Addon Manager installs, and the newest one (FreeCAD/Addons#216)
- feat: one warning at the end of an import or export names what could not be carried over, with the counts: loose lines, texts, dimensions and meshes on export; skipped faces, filled holes, single faces on a hidden tag (they show) and skipped annotations on import. Faces skipped inside sheared and mirrored copies are counted too. The README has a "Known limitations" section (FreeCAD/Addons#216)
- fix(export): a tag hidden in SketchUp is written hidden; it used to come back visible (FreeCAD/Addons#216)

## [0.8.4] - 2026-12-26

- fix(export): an export that fails leaves an existing file as it was. The file used to be emptied before the new content was ready (FreeCAD/Addons#216) (#90)
- fix(export): hidden objects inside a part stay out of the file, such as the box and the cylinder a cut was made from. They used to be written on top of the result. Content of a hidden SketchUp tag, and what is hidden in SketchUp itself, is still exported (FreeCAD/Addons#216) (#90)
- fix(export): objects with the same name in two open documents no longer replace each other (FreeCAD/Addons#216) (#90)
- fix(export): a link array writes every visible element at its own place and scale, not just one copy; a link to a scaled link keeps that scale (FreeCAD/Addons#216) (#90)
- chore: the whole test suite also runs on FreeCAD 26.3, and `SECURITY.md` says how to report a vulnerability in private (FreeCAD/Addons#216) (#91)

## [0.8.3] - 2026-12-21

- fix(import): the layout is chosen by the components a model places, not by every component stored in the file. SketchUp keeps deleted components until Purge Unused is run, and those pushed smaller models into the merged layout, which needs far more memory when parts are placed many times. A file with 2,054 definitions of which 425 are placed now takes about 4 GB instead of 11 GB, and a quarter of the time (#79) (#84)

## [0.8.2] - 2026-12-19

- fix(import): big models with many placed components import without running out of memory. Copies that are only moved or rotated now share their geometry instead of being copied at every nesting level, and face counts no longer build a list of every face. A 174 MB model that froze the PC at 4% now imports (#79) (#81)
- fix: the message for an openskp that is too old now gives the real steps (Tools > Addon Manager, the gear button, Open Python Dependencies, Update All, restart FreeCAD). CI checks that our minimum openskp is never above the version FreeCAD's Addon Manager installs; 0.8.0 and 0.8.1 asked for 1.10.0 while it installed 1.9.0 (#62) (#80)

## [0.8.1] - 2026-12-17

- fix(import): components scaled the same in all directions keep their size when the imported document is saved and opened again. Some came back at full size, so a part placed at 1/200 was 200 times too big. Documents saved before this fix need a new import (#62) (#77)

## [0.8.0] - 2026-12-16

**If you installed an earlier release by hand,** delete the old `Mod/OpenSKPImporter` folder first; your settings are kept. The release zip's folder is now `OpenSKP/`. Addon Manager installs are not affected.

- feat: the add-on's texts can be translated: preferences page, progress bar, undo names, messages and the labels in the document tree. `OpenSKP.ts` is the template, and `CONTRIBUTING.md` says how to add a language (FreeCAD/Addons#216 M4) (#72, #73)
- feat(import): loose lines hidden in SketchUp (Edit > Hide) import hidden, in the "(hidden in SketchUp)" object that already holds hidden faces; they used to show among the visible lines (#75)
- chore: require `openskp>=1.10.0` (was `>=1.8.0`) (#74), which brings these import fixes:
  - dimensions of 2020 and earlier files that are attached to something inside a component are imported instead of being skipped
  - SketchUp 2025 materials that share one picture show it, where some showed a bump map as their colour
  - more files open: SketchUp 3, 4 and 5 files with component thumbnails, and older files with images from before 2014
- fix: saving the preferences page is all-or-nothing: if one value can't be saved, the others go back to what they were and the error is shown (#71)
- chore: the remaining FreeCAD Addon Index review items (FreeCAD/Addons#216): the add-on's name in `package.xml` is `OpenSKP` (settings stay under the same `BaseApp/Preferences/Mod/OpenSKP` path), `<content>` is a bare `<other />`, `docs/` is no longer in the release zip, and the unused root `icon.png` is gone (#71)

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
