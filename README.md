# OpenSKP Import/Export for FreeCAD

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://opensource.org/licenses/MIT)
[![Latest release](https://img.shields.io/github/v/release/iamahsanmehmood/freecad-openskp?label=release)](https://github.com/iamahsanmehmood/freecad-openskp/releases/latest)
[![Downloads](https://img.shields.io/github/downloads/iamahsanmehmood/freecad-openskp/total?label=downloads)](https://github.com/iamahsanmehmood/freecad-openskp/releases)
[![Views](https://img.shields.io/endpoint?url=https%3A%2F%2Fraw.githubusercontent.com%2Fiamahsanmehmood%2Fopenskp%2Fbadges%2Fviews-freecad-openskp.json)](https://github.com/iamahsanmehmood/openskp/blob/badges/views-history.json)
[![GitHub Stars](https://img.shields.io/github/stars/iamahsanmehmood/freecad-openskp?style=social)](https://github.com/iamahsanmehmood/freecad-openskp)

Native SketchUp (`.skp`) import **and export** for FreeCAD — built on
[OpenSKP](https://github.com/iamahsanmehmood/openskp), an MIT-licensed,
from-scratch `.skp` reader/writer. No Trimble SDK and no SketchUp
installation required — installs `openskp` from PyPI automatically via
FreeCAD's Addon Manager.

![The same garden studio model in SketchUp 2025 and in FreeCAD 26.3 after importing it with this add-on](docs/images/import.png)

<sub>SketchUp 2025 and FreeCAD 26.3 with add-on 0.6.0, textures on. The model is
[`docs/samples/garden_studio.skp`](docs/samples/garden_studio.skp), so you can try it yourself.</sub>

## Featured

This add-on, together with the Blender one, was covered by [Blender 3D Architect](https://www.youtube.com/@blender3darchitect):

<table>
<tr>
<td align="center" width="60%">
<a href="https://www.youtube.com/watch?v=q-Gjsa4tuPU"><img src="https://img.youtube.com/vi/q-Gjsa4tuPU/mqdefault.jpg" alt="Blender and FreeCAD Can Now Read and Write SketchUp Files (video)" width="100%"></a><br>
<b>Blender and FreeCAD Can Now Read and Write SketchUp Files</b><br>
<sub>Blender 3D Architect · October 2026</sub>
</td>
</tr>
</table>

## What it does

**Import** parses a `.skp` file's real geometry (planar faces and loops,
not a triangulated mesh) and rebuilds it as native FreeCAD `Part.Face` /
`Part.Compound` B-rep geometry - walking the full placed scene graph
(components, groups, nested instances) and composing world-space
transforms, so a component placed 50 times ends up in the right 50
places, not just modeled once.

**Import options** are under **Edit > Preferences > Import-Export > SketchUp**:
the component layout, solids, assemblies, curved surfaces, texts and dimensions,
and textured materials, each with its default. They are the same parameters as
under Tools > Edit parameters > `BaseApp/Preferences/Mod/OpenSKP`, named below;
the page stores a value only when it differs from its default. Arguments passed
to `freecad.openskp_importer.importer.import_skp()` from Python override them.

**Component hierarchy** (the default below 1,000 placed definitions): the model tree
follows SketchUp's own structure, so each part can be inspected, measured or
rebuilt on its own.

![The FreeCAD model tree with the Deck tag expanded: 40 Deck board links to one Deck board part, selected in the 3D view](docs/images/structure.png)

- Every component definition becomes an `App::Part`, kept in a hidden
  **SketchUp components** group, holding its own faces and loose edges as
  one shape, and a link for every component or group placed inside it.
  Components that are defined in the file but not placed anywhere are
  imported too, unless they bring the file to 1,000 or more definitions;
  then only the placed ones are (`MergeOnImport` = `false` imports them all).
- Every placement is an `App::Link` to its definition, labelled with the
  instance's name, carrying its position, rotation, non-uniform scale and
  mirroring. Edit a definition and every placement follows.
- The model itself is an `App::Part` named after the file, with one group
  per SketchUp tag used at its top level. A tag hidden in SketchUp imports
  hidden; a tag on a nested instance is kept in the link's `SketchUpLayer`
  property, and hides that link when the tag is hidden.
- A group or component hidden in SketchUp itself (Edit > Hide, apart from
  any tag) imports as a hidden link. Faces and loose lines hidden that way go into a
  second object next to the definition's geometry, labelled "(hidden in
  SketchUp)" and hidden too. Each of these objects has `SketchUpHidden`
  set, and nothing is left out: show it again to see it. Export writes it
  back hidden in SketchUp too, unless you have shown it again in FreeCAD.
- An unpainted face shows the paint of the instance that places it, as in
  SketchUp. Where one component is placed with different paints, each
  paint gets its own definition, labelled with the material name (for
  example "Leg (Red)").
- A placement that is sheared (a 3x3 that is not a rotation and a scale per
  axis, which SketchUp allows and a link cannot hold) is imported as a
  placed copy of the component's geometry instead, labelled "(sheared
  copy)", and reported in the console.

**Merged** (automatic at 1,000+ placed definitions, or on demand): one compound per
SketchUp tag, with no component objects. It is much lighter for a large model,
where thousands of definitions would each become an `App::Part` with its own
origin (see
[Performance](#performance-on-large-files--read-this-before-importing-a-big-model)).
When `MergeOnImport` is not set, files that place fewer than 1,000 definitions
use the component hierarchy and files that place **1,000 or more** switch to the
merged layout automatically, printing a console message with the definition
count and how to force the hierarchy. Requesting assemblies (`ImportAssemblies`
set to `true` or `assemblies=True`) also keeps the component hierarchy unless
`MergeOnImport=true` or `merge=True` is set explicitly. Your explicit choice
always wins: open
Tools > Edit parameters, go to `BaseApp/Preferences/Mod/OpenSKP`, and add a
Boolean `MergeOnImport` set to `true` (always merged) or `false` (always keep
the component hierarchy); from Python, pass `freecad.openskp_importer.importer.import_skp(path, doc,
merge=True)` or `merge=False` to override both the preference and the automatic
threshold.

**Solids** (an option, off by default): SketchUp stores only faces, so a
board or a leg arrives as a hollow set of faces. With `MakeSolids` set to
`true` (Tools > Edit parameters, `BaseApp/Preferences/Mod/OpenSKP`, Boolean)
or `import_skp(path, doc, solids=True)`, each component's own faces are sewn
and every closed shell becomes a solid, with its volume, ready for booleans
and measurements. Faces that close no volume stay faces, and the console
says how many. It works in both layouts; in the hierarchy each component's
geometry object becomes the solid and its links place it. Colours stay on
their faces.

**Assemblies** (an option, off by default): in the component hierarchy,
setting `ImportAssemblies` to `true` (Tools > Edit parameters,
`BaseApp/Preferences/Mod/OpenSKP`, Boolean) or passing
`import_skp(path, doc, assemblies=True)` builds every component or group
definition that contains other components or groups as a FreeCAD 1.x
`Assembly::AssemblyObject` instead of an `App::Part`, ready to open and add
joints in the Assembly workbench. Leaf definitions with only their own
geometry stay `App::Part`, and since SketchUp stores no kinematic joints,
imported assemblies start with an empty `Joints` group and keep every link's
placement as imported. When FreeCAD's Assembly module is not present, the
import falls back to `App::Part`. Export follows `Assembly::AssemblyObject`
containers the same way it follows `App::Part` and `App::Link`, skipping
joint/view/BOM/simulation metadata groups.

**Curved surfaces — circles, cylinders, cones and spheres** (`FitCurvedSurfaces`,
off by default): SketchUp has no curved B-rep surfaces, storing cylinders, cones
and spheres as flat facets joined by soft/smooth edges (alongside analytic
`ArcCurve`s on circular rims). With `FitCurvedSurfaces` set to `true` (Tools >
Edit parameters, `BaseApp/Preferences/Mod/OpenSKP`, Boolean) or
`import_skp(path, doc, curved_surfaces=True)`:

- Faces joined by soft or smooth edges are grouped into candidate surfaces:
  cylinders and cones/frustums (including partial revolutions, pointed cones,
  and inward cylindrical hole bores) recognised from `Definition.arcs` become
  true FreeCAD `Part.Cylinder` / `Part.Cone` faces, and full spheres, domes and
  spherical bands whose vertices fit a single radius within `1e-3 * r` become
  true `Part.Sphere` faces.
- Analytic circles and circular arcs bounding planar faces (discs, end caps,
  circular holes in plates, half-discs) become true `Part.Circle` / `Part.Arc`
  edges, matching the fitted curved walls so `MakeSolids` sews them into exact
  B-rep solids (and promotes closed `Part.Sphere` faces directly to solids).
- Smoothed groups that do not fit within tolerance stay faceted (with a count
  in the console report), and any circle shared with a wall that stayed faceted
  keeps its polygon segments so neighbouring faces stay water-tight connected.

**Annotations — texts and dimensions** (`ImportAnnotations`, on by default):
SketchUp positioned texts (`Definition.texts`) and linear dimensions
(`Definition.dimensions` in both classic and 2021+ VFF files) import as FreeCAD
Draft `Text` and `LinearDimension` objects (#29):

- In the component hierarchy, root annotations sit in an **Annotations** group
  inside their tag's group, and annotations owned by a component or group
  definition belong to an **Annotations** group inside that component's
  `App::Part` (so every `App::Link` places them with the component, and sheared
  placements transform nested annotations into their enclosing scope).
- In the merged layout, annotations are transformed into world space and
  grouped per SketchUp tag (`Annotations` / `Annotations (<tag>)`).
- Dimensions carrying `Dimension.offset_vector` apply their offset vector and
  plane normal (with a guaranteed non-parallel fallback `Normal` for vertical
  and unplaned dimensions), while dimensions without an `offset_vector` sit
  directly on `a`–`b`; `"<>"` in custom dimension text maps to Draft's `"$dim"`
  measured-value token.
- **What is skipped and reported:** screen texts (`leader_type == 0`), texts
  with no 3D position, axis-constrained dimensions whose `a`–`b` segment is not
  parallel to the constraint axis, and dimensions with unresolved endpoints are
  skipped rather than misplaced and counted in the console report, and leader
  texts are placed at `label_point` without drawing a separate leader arrow line
  (`SketchUpAnchorPoint` records the anchor). Errors anywhere in the annotation
  pass are caught without leaving orphan Draft objects behind and reported once
  without aborting geometry import.
- To skip annotations, set Boolean `ImportAnnotations` to `false` under
  `Tools > Edit parameters > BaseApp/Preferences/Mod/OpenSKP` or pass
  `import_skp(path, doc, annotations=False)`.

**Textured materials** (`ImportTextures`, off by default): setting Boolean
`ImportTextures` to `true` under `Tools > Edit parameters >
BaseApp/Preferences/Mod/OpenSKP` or passing `import_skp(path, doc,
textures=True)` imports SketchUp image textures alongside the B-rep geometry
(#30):

- When off (the default), the imported document has no Python proxy objects and
  no texture properties. When on, **only** geometry objects with at least one
  textured face become `Part::FeaturePython` (rendering textures and crisp B-rep
  edges in a Coin3D `"Textured"` display mode, while `"Flat Lines"` and `"Shaded"`
  remain available for solid colours; mirrored placements of textured components
  import as placed copies so backface culling stays accurate on two-sided faces);
  every untextured object stays a plain C++ `Part::Feature`. Editing a face's
  `DiffuseColor`, `LineColor`, `LineWidth`, or `Transparency` later updates
  `"Textured"` mode as well (replacing a recoloured face's texture with the chosen
  solid colour).
- Each unique image is stored **once per document** (`OpenSKPTextures`, written
  once per import) and shared as a single Coin3D `SoTexture2` node per material
  even across many component definitions and `App::Link` placements, decoded with
  FreeCAD's built-in Qt `QImageReader` (`PNG`, `JPEG`, `BMP`, `GIF`, `TGA`, `TIFF`,
  `WebP`), with per-vertex UVs from `openskp`'s `face_uv_basis` and
  `compute_face_uv` covering inherited component paint, distinct front and back
  faces, positioned (`uv_transform`) and projected (`uv_projected`) textures,
  fitted curved surfaces (`FitCurvedSurfaces`), material/cutout opacity, and
  SketchUp HLS colourized (`shift` and `tint`) textures. A corrupt texture or a
  format Qt cannot read never stops the import: its faces fall back to solid
  colours, and the failure count is reported once.
- **Opening a saved `.FCStd` without the add-on**: every textured
  `Part::FeaturePython` saves its full B-rep `Shape`, per-face solid
  `ViewObject.DiffuseColor`, and `"Flat Lines"` fallback display mode in the
  `.FCStd` archive (restoring `"Textured"` automatically when reopened with the
  add-on, while preserving any other display mode chosen before saving). Opening
  a saved `.FCStd` file on a machine without `freecad-openskp` installed
  immediately shows all shapes and solid face colours (FreeCAD logs a standard
  missing-proxy warning and displays `"Flat Lines"` solid colours in place of the
  textures).

The two layouts show exactly the same geometry: the tests import every
fixture both ways and compare faces, areas, vertices and edges
(`tests/test_hierarchy.py`), and check in FreeCAD's real GUI that the 3D
view draws the same extent for both (`tests/gui_hierarchy.py`).

If a source polygon is slightly non-planar and cannot be constructed as a
planar face, a simple outline is triangulated without moving any of
its 3-D boundary vertices. Concave outlines are supported; already valid
planar faces stay single faces. Non-planar face triangulation needs no optional
mesh dependencies. Each triangle inherits its source face's material,
and component/layer nesting is unchanged. Repaired and rejected source faces
are reported with their face ID and component name.

This new fallback only handles simple, single-loop polygons; the importer's
existing handling of faces with holes is unchanged. Self-intersecting or
degenerate projected outlines are not triangulated.

Each *unique* component/group definition's geometry is built exactly
once and cached; every placement after the first is a cheap
`Shape.copy()` + `transformShape()`, not a rebuild from scratch. This
matters a lot in practice - see the large-file numbers below.

Loose edges (construction lines/structural framing - a light-gauge-steel
member is routinely drawn this way, not as a solid) import too, as
`Part.Wire` geometry in the same compound as the faces - a definition
can have both. Found missing on a real structural-framing file (1,077
runs across 93 of 145 definitions, silently invisible before this) - the
same gap already found and fixed in the
[Blender addon](https://github.com/iamahsanmehmood/blender-openskp).

![The garden model in FreeCAD 26.3, and the .skp file exported from it opened in SketchUp 2025 with its components, holes and textures](docs/images/export.png)

**Export** (File -> Export, or File -> Save As with a .skp extension)
writes selected FreeCAD objects back to a native `.skp` file, preserving
component hierarchy (#28): each definition (`App::Part` or
`Assembly::AssemblyObject`) reached through `App::Link` becomes one
SketchUp component definition in bottom-up order, and each `App::Link`
becomes a component instance carrying its placement, non-uniform scale,
mirroring (`matrix3x3`) and `SketchUpLayer` tag, while hidden unplaced
definitions are skipped. Plain objects outside links (such as merged-import
compounds, sheared copies, or standalone FreeCAD shapes) stay loose
geometry at the file's root, keeping flat export as a fallback. Each
face's outer boundary and any holes are preserved, and exported world
geometry matches the flat export (see `tests/test_export.py` and
`tests/test_hierarchy.py`).

**Layer export**: imported tag groups and links keep their SketchUp tag in
`SketchUpLayer`, and faces that carry their own SketchUp tag (for example,
`"Glazing"` window faces inside a component on another tag) keep it in
`SketchUpFaceTags` (a native `App::PropertyStringList` that survives saving and
reopening `.FCStd` documents). Export writes each face's own tag back when set,
falling back to the enclosing object's `SketchUpLayer` or (for freshly modelled
FreeCAD content) its `Label`.

**Material export**: on import, geometry objects keep each face's SketchUp
material name in `SketchUpFaceMaterials` (and its imported colour in
`SketchUpFaceColors` on plain `Part::Feature` objects, or in
`SketchUpFaceUVsJSON` on textured `Part::FeaturePython` objects), surviving
`.FCStd` save and reopen. On export, faces whose `ViewObject.DiffuseColor` was
not changed in FreeCAD (and all faces in headless `freecadcmd` sessions) keep
their original SketchUp material names, deduplicated across faces and objects;
only faces recoloured in FreeCAD or modelled directly in FreeCAD receive
`Color_RRGGBB` (or `Color_RRGGBB_Axx` when translucent) names. Materials that
were unused in the source `.skp` file (assigned to no face) are not written
back. Objects imported with `ImportTextures` (`textures=True`) also export
their textured materials, back-face paints, and per-face `front_uv` / `back_uv`
mappings in both GUI and headless sessions.

**Materials** carry over on import as `ViewObject.DiffuseColor` (one RGBA entry
per `Shape.Faces`, FreeCAD's own per-face-colour mechanism): each face's own
paint, or whatever an ancestor group/component painted itself with when the
face has none, or a neutral default when nothing was ever painted — matching
SketchUp's own paint-inheritance rule. Solid colours and opacity are applied by
default (and texture images when `ImportTextures` / `textures=True` is enabled;
see above). Deliberately skips a face's Color-by-Tag layer colour fallback, as
real painted files resolve through `material_id` long before that fallback
would matter. `ViewObject.DiffuseColor` is applied under the real GUI
(`ViewObject` does not exist under headless `freecadcmd`), while the underlying
colour and texture resolution is exercised in both (`tests/test_import.py`,
`tests/test_textures.py`, and `tests/gui_hierarchy.py`).

**Layers in the merged layout** (SketchUp calls them "tags") carry over too -
unlike materials, which fit onto the existing single-compound design as
one color per face, a layer needs its own object to be independently
toggleable at all, since FreeCAD has no per-face visibility the way it
has per-face color. So import now produces **one `Part::Feature` object
per distinct layer** actually used in the file (not always a single
"SketchUpImport" object anymore), each labeled with its real layer name.
A layer switched off in SketchUp's own Tags panel imports with that
object's `Visibility` already off - one click (or `Space`) to toggle it
back on, independent of every other layer. Verified against a real
145-definition structural-framing production file: 11 distinct layers,
2 genuinely hidden in the source file (cladding layers) - both objects
correctly imported hidden, structural framing alone visible by default.
Faces, loose lines, groups and components hidden in SketchUp itself (Edit > Hide) go
into one more object per tag, labelled for example "Layer0 (hidden in
SketchUp)", imported hidden.

A tag hidden in SketchUp and still hidden in FreeCAD is written hidden again.
Faces, tags and materials carry over in both directions; the next section says
what does not.

## Known limitations

When an import or export can't carry something over, one warning at the end
names it with the count, for example `not everything was exported; left out: 3
loose line(s) or arc(s), 2 text(s) or dimension(s)`. A file that loses nothing
gives no warning.

**Import**

- A face FreeCAD can't build is skipped. When only its holes are the problem,
  the face is kept with its holes filled.
- Texts without a 3D position, dimensions tied to an axis their points don't
  follow, and dimensions whose end points can't be found are skipped.
- Texts and dimensions, textures, solids and curved surfaces are options; see
  above.
- Scenes, styles, section planes, guides and attributes are not imported, and
  the import does not mention them.
- A sheared copy holds all its tags in one object, so content on a hidden tag
  shows there. Single faces on a hidden tag show too (the warning counts
  them), and a tag that holds only such faces is written back visible.

**Export**

- Loose lines and arcs, texts, dimensions, meshes and point clouds are not
  written. Lines that bound a face are.
- Curved surfaces are written as flat triangles; SketchUp has no others.
- SketchUp's own default tag (Untagged) is always written visible.

## Performance on large files — read this before importing a big model

CAD kernels (FreeCAD's underlying OpenCASCADE) construct exact,
parametric, topologically-validated B-rep geometry — real curves,
validated closed wires, planar faces that support later fillets/booleans/
precise measurement. That's inherently more expensive per-object than a
renderer's triangle-placement job, so a 200,000+-face building model
accumulates real per-piece cost regardless of implementation quality.
This is a limitation of the CAD-kernel approach in general (true of
Revit/ArchiCAD/Navisworks on big federated models too), not a defect
unique to this addon.

Measured on a real production file — 5,554 placed instances, 2,747
unique component/group definitions, 358,188 faces in the final compound:

| Phase | Time |
|---|---|
| Parse (`openskp` reads the file) | ~93s |
| Build + place geometry (unique definitions cached, placements copied) | ~135s |
| Assign shape / other | ~70s |
| **Total** | **~297s (~5 min)** |

Those numbers are for the merged layout. In the component hierarchy the
same file would become one `App::Part` per definition and one `App::Link` per
placement (thousands of objects, each `App::Part` with its own origin), so
models that place 1,000 or more definitions switch to the merged layout automatically
unless you explicitly choose the hierarchy (see [What it does](#what-it-does)).

**Hierarchy vs. merged layout (`tests/bench_large_hierarchy.py`)** — measured on
FreeCAD 1.1.3 (Linux x86_64) across three nested synthetic `.skp` models written
with `openskp.create()` (80% 6-face box leaf parts, 10% sub-assemblies placing 4
leaves + 1 base face, 10% top-level bays placing 2 sub-assemblies + 1 leaf across
4 tags), each run in a fresh process:

| Definitions | Layout | Document objects | Headless (`freecadcmd`) | FreeCAD GUI (`AppRun`) |
|---:|---|---:|---|---|
| **100** | Merged (`merge=True`) | **4** (`4 Part::Feature`) | 0.21 s · +34 MB RSS (134 MB peak) | **1.04 s** · +65 MB RSS (602 MB peak) |
| **100** | Hierarchy (`merge=False`) | **1,124** (`101 App::Part`, `707` origin objs, `90 Part::Feature`, `120 App::Link`, `5` groups) | 0.15 s · +34 MB RSS (133 MB peak) | **2.71 s** · +187 MB RSS (723 MB peak) |
| **1,000** | Merged (`merge=True`) | **4** (`4 Part::Feature`) | 1.60 s · +195 MB RSS (309 MB peak) | **3.98 s** · +324 MB RSS (874 MB peak) |
| **1,000** | Hierarchy (`merge=False`) | **11,114** (`1,001 App::Part`, `7,007` origin objs, `900 Part::Feature`, `1,200 App::Link`, `5` groups) | 1.29 s · +187 MB RSS (302 MB peak) | **23.29 s** · +1,490 MB RSS (2,040 MB peak) |
| **5,000** | Merged (`merge=True`) | **4** (`4 Part::Feature`) | 8.20 s · +863 MB RSS (1,088 MB peak) | **18.09 s** · +1,389 MB RSS (2,053 MB peak) |
| **5,000** | Hierarchy (`merge=False`) | **55,514** (`5,001 App::Part`, `35,007` origin objs, `4,500 Part::Feature`, `6,000 App::Link`, `5` groups) | 14.34 s · +827 MB RSS (1,051 MB peak) | **168.38 s** · +7,160 MB RSS (7,808 MB peak) |

Headless `freecadcmd` stays fast at every size because no Coin3D view providers
or Qt model-tree items exist, whereas in the real GUI every `App::Part` brings 7
origin objects (8 view providers per part before its geometry and links), pushing
1,000 definitions past +1.5 GB / 23 s and 5,000 definitions past +7.1 GB / 2m 48s
(over 9x the time and 5x the memory of `merge=True`). When `MergeOnImport` is not
set, files that place **1,000 or more** definitions therefore import in the merged
layout automatically and print a console message stating how many definitions
the file places and how to keep the component hierarchy (`MergeOnImport` set to
`false` under `Tools > Edit parameters > BaseApp/Preferences/Mod/OpenSKP`, or
`merge=False` from Python). An explicit `MergeOnImport` preference (`true` or
`false`) or `merge=True/False` argument always wins; when the hierarchy layout
is forced on a file with 1,000 or more definitions, the importer prints a
console warning suggesting `MergeOnImport`.

Progress is visible throughout — FreeCAD's native progress bar
(`Base.ProgressIndicator`) in the GUI, periodic console output under
`freecadcmd` — so a multi-minute import doesn't look identical to a hang.

The importer deliberately builds each *unique* definition's geometry once
and caches it (see [What it does](#what-it-does) above); the naive
per-placement approach would have needed 358,198 individual `Part.Face`
constructions here instead of ~217,000, a different complexity class, not
just a slower constant.

## Installation

**Tested with** FreeCAD 26.3 (Python 3.13) and 1.1.3 (Python 3.11): every change
runs the whole test suite on both, on Linux. Start-up is also checked on 1.1.4.
The add-on needs FreeCAD 1.1 or newer.

### FreeCAD Addon Manager (recommended)

Install **OpenSKP** from **Tools → Addon Manager** (once listed
on the official FreeCAD Addon Index). The Addon Manager reads `package.xml`
and automatically installs the required Python dependencies
(`openskp>=1.10.0`, `defusedxml`, and `numpy`) into FreeCAD's Python
environment.

### Manual installation

If you install manually instead of using the Addon Manager, copy the add-on
folder into FreeCAD's `Mod/` directory **and** install its Python dependencies
into FreeCAD's Python environment:

1. **Get the add-on files** (either option):
   - **Download (no git required)**: grab the zip from the
     [latest release](https://github.com/iamahsanmehmood/freecad-openskp/releases/latest),
     extract it, and copy the resulting `OpenSKP` folder into FreeCAD's
     `Mod/` directory.
   - **Git clone (to track updates)**:
     ```bash
     git clone https://github.com/iamahsanmehmood/freecad-openskp.git
     ```
     Copy (or symlink) the cloned folder into FreeCAD's `Mod/` directory.

   If you installed an earlier release by hand, delete the old
   `Mod/OpenSKPImporter` folder first; your settings are kept. Addon Manager
   installs are not affected.

   `Help → About → "Report an issue"` shows your `Mod/` path if unsure.

2. **Install Python dependencies into FreeCAD's Python**:
   - Standard FreeCAD builds (AppImage, macOS bundle, Windows installer, conda):
     run `pip` using FreeCAD's own Python executable (or from FreeCAD's
     built-in Python console):
     ```bash
     pip install "openskp>=1.10.0"
     ```
     (`openskp` pulls in `defusedxml` and `numpy` automatically.)
   - **Debian / Ubuntu system FreeCAD packages** (e.g. `apt install freecad`,
     which uses the system Python and does not preinstall `defusedxml` — see
     [#62](https://github.com/iamahsanmehmood/freecad-openskp/issues/62)):
     install `python3-defusedxml` from APT and install `openskp>=1.10.0` into
     FreeCAD's Python environment:
     ```bash
     sudo apt install python3-defusedxml
     pip install "openskp>=1.10.0"
     ```
     (Use FreeCAD's Addon Manager or a virtual environment if your Debian/Ubuntu
     system Python enforces PEP 668 `--break-system-packages`.)

Restart FreeCAD, then **File → Open** or **File → Import** a `.skp` file. If a
required Python dependency is missing or `openskp` is older than `1.10.0`, the
add-on prints one clear installation/upgrade message in the Report View instead
of failing with a traceback.

## Verification status, stated plainly

The core geometry pipeline (parse → walk scene graph → compose transforms →
build B-rep faces) has been tested end-to-end against real `.skp` fixtures
via FreeCAD's headless `freecadcmd`, calling `freecad.openskp_importer.importer.import_skp()`
directly:

| Fixture | Faces | Loose edges | Result |
|---|---|---|---|
| `capilla_quiroz_v17.skp` | 192 | 20 | 192 faces + 20 loose edges imported, 0 invalid |
| `gondola_v20.skp` | 39,352 | — | 39,352 imported, 0 invalid |
| `SU_File.skp` | 32 | 0 | 32 imported, 0 invalid |
| `Test_Component.skp` | 124 | 0 | 106 source polygons; 14 non-planar polygons become 32 planar triangles, 0 skipped. All original boundary vertices retained; sews into one valid closed solid and passes the detailed BOP check. See `tests/test_nonplanar.py` |
| `arcs_2017.skp`, `arcs_2021.skp` | 2 | 1 | The same model saved as SketchUp 2017 and 2021: a disc and a half disc (2 faces) and one loose 90 degree arc, which imports as a single real arc edge (radius 254 mm, length 398.98 mm), not a polyline. Pinned in `tests/test_import.py` (`check_arcs`) |
| `instance_scale_term_2021.skp`, `instance_scale_term_v6.skp` | 12 | 0 | One 100 in cube placed twice, scaled through the 3x3 and through the matrix's scale term (openskp#444), saved as SketchUp 2021 and 6. Both cubes import 1 in wide, at x = 0 and 20 in, as SketchUp reports. Pinned in `tests/test_import.py` (`check_scale_term`) |
| `plate_with_hole_2017.skp`, `plate_with_hole_2021.skp` | 30 | 0 | A 20 x 20 x 2 in plate with a radius 4 in circular through-hole, saved via SketchUp's own library as 2017 and 2021. With `FitCurvedSurfaces` + `MakeSolids`, imports as a 7-face closed solid with true `Part.Circle` hole wires and an inward `Part.Cylinder` bore (`tests/test_curved_surfaces.py`) |
| `cylinder_2017.skp`, `cylinder_2021.skp`, `frustum_2017.skp`, `frustum_2021.skp`, `sphere_2017.skp`, `sphere_2021.skp`, `smoothed_blob_2017.skp`, `smoothed_blob_2021.skp` | 26 / 26 / 128 / 168 | 0 | Cylinder (`r = 5`, `h = 12` in), frustum (`r1 = 6`, `r2 = 3`, `h = 4` in), sphere (`r = 5` in), and an asymmetric smoothed blob, saved via SketchUp's library as 2017 and 2021. With `FitCurvedSurfaces`, cylinder, frustum and sphere become `Part.Cylinder`, `Part.Cone` and `Part.Sphere` B-rep solids while the smoothed blob stays 168 planar facets (`tests/test_curved_surfaces.py`) |
| `annotations_2017.skp`, `annotations_2021.skp` | 2 | 0 | SDK-saved model in SketchUp 2017 and 2021 formats: a root slab (`Layer0`), a `Beam` component placed on `Framing`, 1 leader text (`Apex label`), 1 screen text (`Title block note`, skipped with no 3D position), and 2 linear dimensions (36 in at root, 24 in inside `Beam`), verified headlessly and in the GUI (`tests/test_annotations.py`, `tests/gui_hierarchy.py`) |
| `Untitled.skp` | 1,588 | — | 1,554 imported, 34 skipped, 6 invalid — all traced to the same known overlapping-hole geometry documented in [openskp#285](https://github.com/iamahsanmehmood/openskp/issues/285); the importer falls back to the face's outer boundary alone rather than dropping it, and still fails only on the genuinely degenerate cases |
| A real structural-framing file (outside the repo) | 9,652 | 1,077 | All faces and loose edges imported, 0 skipped — 93 of the file's 145 definitions were entirely or partly loose-edge (light-gauge-steel members drawn as construction lines), previously silently invisible |

**Arcs, circles, cylinders, cones and spheres.** A loose arc or circle drawn in SketchUp (a run of straight
edges that SketchUp also stores as one exact arc) imports as a real FreeCAD arc or circle with a centre and
a radius, not a polygon. Faces stay faceted by default; with `FitCurvedSurfaces` enabled, circles and
circular arcs bounding flat faces become real circle/arc edges and soft/smooth cylinder, cone/frustum and
sphere groups become real `Part.Cylinder`, `Part.Cone` and `Part.Sphere` surfaces. A non-uniformly scaled
arc (an ellipse) stays a polyline.

Materials are cross-checked against `openskp`'s own resolved
`materials_by_id` for the same fixtures (not just "some color got
produced"): `capilla_quiroz_v17.skp`'s 16 declared materials resolve
down to 9 distinct face colors actually used, including its two
translucent glass materials (alpha 0.5 and 0.7 exactly) landing on the
right faces; `SU_File.skp` carries no materials at all, and every one of
its 32 faces correctly falls back to the shared default. On the same
real structural-framing production file above, 9,677 faces resolved to
6 distinct colors from the file's 35 declared materials in 4.4s, every
face getting exactly one color (verified 1:1 against `Shape.Faces`,
since `ViewObject.DiffuseColor` is positional).

Layers were verified the same way, plus visually in a real interactive
FreeCAD session: on the same structural-framing production file, 11
`Part::Feature` objects were created (one per layer, matching `Layer0`
plus the 10 layers actually used by placements), the two cladding layers
(`wall_external_cladding_1`, `wall_internal_cladding_1`) showed the
closed-eye Outliner icon and rendered hidden in the 3D view exactly as
SketchUp's own Tags panel has them, and every other layer rendered
visible - the structural framing skeleton alone, cladding hidden, without
manually toggling anything.

Layer export was round-tripped on the same structural-framing production
file: imported (11 layer objects), immediately re-exported with no
changes, re-parsed independently, and the resulting `model.layers` names
matched the original 11 exactly - a real end-to-end check, not just "an
object's Label got read."

Material export was checked with a stand-in object carrying real
`ViewObject.DiffuseColor` data (headless `freecadcmd` has no real
`ViewObject` at all, the same constraint materials-import has - see
`tests/test_export.py`'s own module docstring): two boxes, one solid
red, one mixed red/50%-translucent-blue, exported and re-parsed -
exactly 2 distinct materials registered (red deduplicated across both
objects, not registered twice), and faces split 9-red/3-blue, matching
exactly. The underlying `ViewObject.DiffuseColor` property itself was
already confirmed correct in a real interactive session for
materials-*import*; export reads that same property back.

**Non-uniform scale** is verified explicitly, not just assumed to work
because rotation/translation do: a synthetic file places one component
three ways - identity, a 2x/3x/0.5x non-uniform scale, and that same
scale combined with a 90° rotation - with the expected world-space
bounding box for each computed directly from the placement matrices,
independent of any openskp/FreeCAD code. This caught a real bug (see
`freecad/openskp_importer/importer.py`'s own "Non-uniform scale" docstring section): without
`checkScale=True` on `Shape.transformShape()`, FreeCAD/OCCT silently
collapses non-uniform scale to its geometric mean, so a 2x/3x/0.5x
placement came back a flat ~1.44x on every axis instead. Fixed, and
pinned as `tests/test_import.py`'s `check_nonuniform_scale()`.

**Verified interactively, not just headlessly:** the
`addImportType` registration (now in `freecad/openskp_importer/init.py`;
`tests/test_registration.py` checks that FreeCAD performs it at startup) - **File → Open** on a real `.skp` file in
FreeCAD's actual GUI (not just `freecadcmd`) opens it correctly, producing
the expected per-layer objects with materials and hidden-layer visibility
applied. `freecadcmd`'s headless mode still can't exercise
`ViewObject`-dependent behavior at all (materials/layer visibility), so
that half is checked both ways - data-only under `freecadcmd`, visually
under the real GUI - rather than headlessly alone.

## Security

Please report security problems in private, through the repository's Security
tab; see [SECURITY.md](SECURITY.md).

## Contributing

Bug reports, feature requests, and PRs are welcome — see
[CONTRIBUTING.md](CONTRIBUTING.md) for dev setup, running the tests, and
the PR process. This project follows the
[Contributor Covenant](CODE_OF_CONDUCT.md).

## License

MIT — see [LICENSE](LICENSE).
