# Vendored dependency: openskp

`vendor/openskp/` is a vendored copy of [openskp](https://github.com/iamahsanmehmood/openskp)
(PyPI: [`openskp`](https://pypi.org/project/openskp/)), pinned to
the **1.8.0 release** (tag `python-v1.8.0`, commit
[`fe47a09`](https://github.com/iamahsanmehmood/openskp/commit/fe47a09662e7847621a5752e514fe03f1b692d8a),
also on [PyPI](https://pypi.org/project/openskp/1.8.0/)). The copy is identical
to the files in the PyPI wheel. Pins before 1.4.0
were commits on `main` because 1.3.0 predated fixes this add-on needs (see
"Why this release" below).

## Why vendored instead of a declared dependency

Per FreeCAD's own [dependency guidance](https://freecad.github.io/Addon-Academy/Topics/Dependencies),
a Python dependency should first be checked against the
[Python allow-list](https://freecad.github.io/Addon-Academy/Topics/Dependencies/Allow-List)
before vendoring. `openskp` is not on that list, and even a declared
(non-allow-listed) dependency isn't auto-installed by the Addon Manager -
users would have to `pip install openskp` into FreeCAD's own embedded
interpreter manually before the addon would even import. Vendoring avoids
that friction entirely, and openskp meets the guidance's own criteria for
"vendor with care": pure Python in everything this addon actually uses (the one
compiled dependency, `mapbox_earcut`, is only needed by openskp's scene/mesh
triangulation, which this importer doesn't call - see below), permissively (MIT) licensed - compatible with this addon's own
MIT license - small, and stable.

## What's different from upstream

Nothing. `vendor/openskp/` is byte-for-byte `packages/python/src/openskp/` at
the pinned commit (plus this add-on's own `LICENSE` copy, which upstream keeps
at the repository root).

Until 2026-10-17 this section described one local modification, making
`import mapbox_earcut` optional so `import openskp` works in FreeCAD's bundled
Python ([freecad-openskp#3](https://github.com/iamahsanmehmood/freecad-openskp/issues/3)).
That change is now upstream
([openskp#406](https://github.com/iamahsanmehmood/openskp/pull/406)), so the
local patch is gone.

## Why this release

Moved on 2026-12-04 from 1.7.0 (`506bcbd`). What the new copy changes for this
add-on:

- **Text labels sit where SketchUp shows them.** A text's leader is now read as
  SketchUp stores it, a vector from the anchor point, in `TextEntity.leader`
  (`label_point` holds the same value). The importer used to place the label at
  that value as if it were a position, so every leader text landed near the
  model origin. It now adds the vector to the anchor, and for labels that follow
  the view it uses the saved camera (`SkpModel.camera`, new in 1.8.0). Texts
  attached to a face, or to a vertex inside a component, now carry their anchor
  `point` as well ([openskp#754](https://github.com/iamahsanmehmood/openskp/pull/754), [#285](https://github.com/iamahsanmehmood/openskp/issues/285)).
- **Export:** `create()` gives every file its own random GUID, so two files the
  add-on writes no longer collide when SketchUp loads both as components, and new
  files open with OpenSKP's own start view and plain white style instead of
  SketchUp's template. The package no longer carries any file made by SketchUp
  ([openskp#559](https://github.com/iamahsanmehmood/openskp/issues/559)). A textured material's colour is the texture's
  average when Pillow can decode the image, as SketchUp stores it, instead of
  white ([#285](https://github.com/iamahsanmehmood/openskp/issues/285)).
- **More files open:** SketchUp 3 files ([openskp#284](https://github.com/iamahsanmehmood/openskp/issues/284)), scenes
  of files SketchUp 2018 saved ([#754](https://github.com/iamahsanmehmood/openskp/pull/754)), and the styles of classic
  files.
- **Strings keep their spaces:** names of tags, definitions and instances, and
  attribute keys and values keep leading and trailing spaces and line breaks.
- Also new, not used by this add-on: the 2021+ writer `create_vff()`, the
  `openskp` command line, `openskp.dataset`, provenance reports and
  `openskp.scrub`, COLLADA and KMZ export, and scene changes (hidden geometry
  left out, recoloured textures tinted). The importer reads the parsed model,
  not scenes, so those scene changes don't affect it.

The 1.7.0 pin itself moved on 2026-11-25 from 1.6.0 (`5021ffc`). What that copy
changed for this add-on:

- **2021+ texts and component dimensions, dimension offset vectors, and classic
  leaderless texts:** 2021+ texts and linear dimensions inside components belong
  to their owning `Definition` in local coordinates, with tags (`layer`),
  visibility (`hidden`), and screen/leader placement
  ([openskp#623](https://github.com/iamahsanmehmood/openskp/pull/623)); linear
  dimensions carry `plane_x`, `normal`, `offset`, and `offset_vector`
  ([#621](https://github.com/iamahsanmehmood/openskp/pull/621)); and classic
  leaderless 3D texts keep their model coordinates
  ([#604](https://github.com/iamahsanmehmood/openskp/pull/604)).
- **Public texture filename override on export:** `SkpBuilder.add_texture_material`
  and `add_image` accept an explicit `filename=` (and `open_existing()` preserves
  stored texture filenames), so textured export writes neutral bare filenames
  through the public API without touching private writer state
  ([#667](https://github.com/iamahsanmehmood/openskp/pull/667)).
- **More classic and large files open cleanly:** classic 2019 and 2020 files
  with a custom line style on a textured tag now open
  ([#514](https://github.com/iamahsanmehmood/openskp/issues/514),
  [#674](https://github.com/iamahsanmehmood/openskp/pull/674)); classic 2015–2020
  scenes that save shadows or axes alone no longer drop the file's scenes
  ([#661](https://github.com/iamahsanmehmood/openskp/pull/661)); 2021+
  `model.dat` containers whose 32-bit length wrapped (4 GiB+) read in full
  ([#629](https://github.com/iamahsanmehmood/openskp/pull/629)); partial classic
  reads populate `SkpModel.unread_root_entities` without writing directly to
  `stderr` ([#575](https://github.com/iamahsanmehmood/openskp/pull/575),
  [#582](https://github.com/iamahsanmehmood/openskp/pull/582)); and damaged
  files raise `SkpParseError` instead of raw library exceptions
  ([#636](https://github.com/iamahsanmehmood/openskp/pull/636)).
- **Cleaner model metadata:** `Definition.guid` and `Instance.guid` use canonical
  RFC-4122 byte order ([#622](https://github.com/iamahsanmehmood/openskp/pull/622)),
  and 2021+ tag colour records (`materials/Layer_*`) stay out of
  `SkpModel.materials` ([#581](https://github.com/iamahsanmehmood/openskp/pull/581)).
- **Also new, available for future features:** `SkpModel.face_front_color` and
  `face_back_color` ([#550](https://github.com/iamahsanmehmood/openskp/pull/550)),
  `Face.layer` and `Edge.layer` tag names
  ([#615](https://github.com/iamahsanmehmood/openskp/pull/615)), nested
  construction guides with tags and `hidden` flags
  ([#618](https://github.com/iamahsanmehmood/openskp/pull/618),
  [#619](https://github.com/iamahsanmehmood/openskp/pull/619)), and scene
  `Page.capture_flags` / `hidden_entity_ids`
  ([#637](https://github.com/iamahsanmehmood/openskp/pull/637),
  [#660](https://github.com/iamahsanmehmood/openskp/pull/660)).

The 1.6.0 pin itself moved on 2026-11-22 from 1.4.0 (`d673706`). What that copy
changed for this add-on:

- **More classic (pre-2021) files import in full.** A dimension whose
  connection point is a vertex no longer ends the root entity list, which
  dropped everything after it
  ([openskp#484](https://github.com/iamahsanmehmood/openskp/pull/484)); a text
  anchored to an entity no longer throws the reader off for every later
  reference ([#473](https://github.com/iamahsanmehmood/openskp/pull/473)); and a
  SketchUp 2018 file with 11 to 13 component definitions no longer fails with
  "class-ref to non-class slot"
  ([#534](https://github.com/iamahsanmehmood/openskp/pull/534)).
- **Classic textured materials keep their real colour.** Every textured
  material read as colorized, with the image's average colour; the type, mode
  and paint colour now agree with SketchUp's own library
  ([#485](https://github.com/iamahsanmehmood/openskp/pull/485)).
- **A blank SketchUp 2020 file opens** as an empty model instead of failing
  with "implausible definition count"
  ([#490](https://github.com/iamahsanmehmood/openskp/pull/490)).
- **Malformed files fail cleanly:** nesting is limited and a truncated
  `model.dat` is rejected
  ([#512](https://github.com/iamahsanmehmood/openskp/pull/512)).
- **Export:** the writer stores each face's plane with SketchUp's own sign
  ([#489](https://github.com/iamahsanmehmood/openskp/pull/489)). SketchUp
  recomputes the plane on open, so exported files looked the same before; the
  raw record now matches what SketchUp writes.
- Also new, not used by this add-on: a definition's and the model's own
  attribute dictionaries
  ([#530](https://github.com/iamahsanmehmood/openskp/pull/530),
  [#532](https://github.com/iamahsanmehmood/openskp/pull/532)), a 2019/2020
  tag's line style ([#515](https://github.com/iamahsanmehmood/openskp/pull/515)),
  and scene/glTF changes (material names, painted groups, TIFF/TGA/GIF
  textures; [#502](https://github.com/iamahsanmehmood/openskp/pull/502),
  [#538](https://github.com/iamahsanmehmood/openskp/pull/538),
  [#539](https://github.com/iamahsanmehmood/openskp/pull/539)).

The 1.4.0 pin itself moved on 2026-10-27 from `13ae161` (via `4046d12`, an unreleased commit of the same
day; the only difference to 1.4.0 is the writers' group flag, which this add-on
does not use). What that copy added for an import:

- **Instances scaled through the matrix's scale term
  ([openskp#444](https://github.com/iamahsanmehmood/openskp/issues/444)).**
  SketchUp can keep a uniform scale in an instance's transformation instead of
  in its 3x3. Every earlier reader ignored it, so such an instance came out 100x
  its size and 100x its distance from its parent. The add-on converts instance
  matrices itself (`importSKP._to_freecad_matrix`), and it ignored the term
  too up to and including v0.3.0; it now folds it in the same way openskp does.
- **More legacy (pre-2021) files read correctly:** SketchUp 4, 5 and 2019 files
  ([openskp#440](https://github.com/iamahsanmehmood/openskp/pull/440)) and files
  saved through SketchUp's C API as 2019 or 2020
  ([#459](https://github.com/iamahsanmehmood/openskp/pull/459)); a 2021+ scene
  that saves no camera is no longer dropped
  ([#458](https://github.com/iamahsanmehmood/openskp/pull/458)).
- **Faster 2021+ parsing:** the same model data, 2 to 4 times faster on a large
  file ([#439](https://github.com/iamahsanmehmood/openskp/pull/439),
  [#453](https://github.com/iamahsanmehmood/openskp/pull/453)).
- **OBJ and PLY export fixes** that keep material names unique and colours
  ([#421](https://github.com/iamahsanmehmood/openskp/pull/421),
  [#423](https://github.com/iamahsanmehmood/openskp/pull/423)); this add-on does
  not call those exporters.
- **New data this add-on can use later:** `Definition.is_group`
  ([#446](https://github.com/iamahsanmehmood/openskp/issues/446)), and the
  exact centre, radius and angles of every arc and circle in
  `Definition.arcs` ([#462](https://github.com/iamahsanmehmood/openskp/issues/462);
  see freecad-openskp#7). Nothing in the importer reads them yet, so this
  update changes no import beyond the fixes above.

What the previous pin (`13ae161`) already brought:

- **Dimensions anchored inside components
  ([openskp#384](https://github.com/iamahsanmehmood/openskp/pull/384)).** The
  1.3.0 legacy reader lost its place at the first such dimension and silently
  dropped every root entity after it. On a real SketchUp 2017 model (96 placed
  components) it read 75, so about a fifth of the model was missing from the
  import with no error. See
  [openskp#412](https://github.com/iamahsanmehmood/openskp/issues/412).
- **Optional `mapbox_earcut`
  ([openskp#406](https://github.com/iamahsanmehmood/openskp/pull/406)).** See
  above.
- Also new in this copy's legacy (pre-2021) reader: SketchUp 6 files with
  attribute dictionaries
  ([openskp#385](https://github.com/iamahsanmehmood/openskp/pull/385)), and
  SketchUp 3 files, including single-material ones
  ([openskp#407](https://github.com/iamahsanmehmood/openskp/pull/407),
  [#419](https://github.com/iamahsanmehmood/openskp/pull/419)).

## Updating this vendored copy

Export `packages/python/src/openskp/` from the
[openskp repo](https://github.com/iamahsanmehmood/openskp) at the commit you
are pinning, using `git archive` so no `__pycache__/` or untracked files come
along:

```
git -C path/to/openskp archive <commit> packages/python/src/openskp | tar -x -C /tmp/rv
cp -r /tmp/rv/packages/python/src/openskp/. vendor/openskp/
```

Update the pin above, check that `diff -r -x LICENSE vendor/openskp
/tmp/rv/packages/python/src/openskp` is empty, and re-run the tests (`freecadcmd
tests/test_import.py`, `freecadcmd tests/test_export.py`, and
`python tests/test_vendored_without_earcut.py`).
