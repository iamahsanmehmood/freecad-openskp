"""Console-safe SketchUp texture data, UV helpers, document store, and proxies.

This module never imports ``pivy.coin``, ``FreeCADGui``, or
``freecad.openskp_importer.view_providers`` in console/headless sessions; GUI
ViewProviders live in :mod:`freecad.openskp_importer.view_providers` and are
imported lazily only when ``App.GuiUp`` is true.
"""
from __future__ import annotations

import math
import os
import sys

import FreeCAD as App
import Part

translate = App.Qt.translate

INCH_TO_MM = 25.4

_DEFAULT_FACE_RGBA = (200 / 255, 200 / 255, 200 / 255, 1.0)  # matches openskp.Material's own default color

def _material_rgba(material):
    """openskp.Material -> (r, g, b, a) floats in 0-1, FreeCAD's own
    DiffuseColor format. Two independent things can make a material
    translucent - the color record's own alpha byte, and the separate
    `transparency` factor (SketchUp's useTrans) - multiplying both is
    safe either way since an untouched one defaults to fully opaque."""
    r, g, b, a = material.color
    alpha = (a / 255.0) * material.transparency
    return (r / 255.0, g / 255.0, b / 255.0, alpha)

def _material_key(rgba):
    """Rounds a DiffuseColor RGBA (floats 0-1) to a stable, hashable key
    for deduplication - (r, g, b) as 0-255 ints, alpha as a 0-100 int
    percentage (matching openskp's own opacity convention: 1.0/100 is
    fully opaque)."""
    r, g, b, a = rgba
    return (round(r * 255), round(g * 255), round(b * 255), round(a * 100))

def _is_straight_edge(edge):
    if isinstance(edge.Curve, Part.Line):
        return True
    p0 = edge.valueAt(edge.FirstParameter)
    p1 = edge.valueAt(edge.LastParameter)
    chord = p0.distanceToPoint(p1)
    return chord > 0.0 and abs(edge.Length - chord) <= 1e-7 * max(1.0, edge.Length)

def _format_face_color_key(rgba):
    r, g, b, a100 = _material_key(_safe_rgba_float(rgba))
    return f"{r},{g},{b},{a100}"

def _parse_face_color_key(text):
    if not isinstance(text, str):
        return None
    parts = text.split(",")
    if len(parts) != 4:
        return None
    try:
        r, g, b, a100 = (int(p) for p in parts)
    except ValueError:
        return None
    if not (0 <= r <= 255 and 0 <= g <= 255 and 0 <= b <= 255 and 0 <= a100 <= 100):
        return None
    return (r, g, b, a100)

def _set_face_metadata_properties(obj, colors, face_materials, face_tags):
    """Stores per-face SketchUp material names, reference colours, and own face
    tags on ``obj`` in native ``App::PropertyStringList`` properties so they
    survive saving and reopening ``.FCStd`` documents (#55)."""
    shape = getattr(obj, "Shape", None)
    n_faces = shape.countElement("Face") if (shape is not None and not shape.isNull()) else 0
    if n_faces == 0:
        return

    if face_materials is not None and len(face_materials) == n_faces and any(face_materials):
        if "SketchUpFaceMaterials" not in obj.PropertiesList:
            obj.addProperty(
                "App::PropertyStringList",
                "SketchUpFaceMaterials",
                "SketchUp",
                "Per-face SketchUp material names (empty when unpainted); "
                "export keeps them when the face colour is unchanged",
            )
        obj.SketchUpFaceMaterials = [str(m or "") for m in face_materials]

        # Store the imported per-face colour keys on plain objects (textured
        # objects already store RGBA + UVs in SketchUpFaceUVsJSON) so export
        # detects recolouring in FreeCAD and preserves solid materials headlessly.
        if (
            "SketchUpFaceUVsJSON" not in obj.PropertiesList
            and colors is not None
            and len(colors) == n_faces
        ):
            if "SketchUpFaceColors" not in obj.PropertiesList:
                obj.addProperty(
                    "App::PropertyStringList",
                    "SketchUpFaceColors",
                    "SketchUp",
                    "Per-face imported SketchUp colours (r,g,b,a100) used to detect FreeCAD recolouring on export",
                )
                try:
                    obj.setEditorMode("SketchUpFaceColors", 2)
                except Exception as exc:
                    App.Console.PrintLog(f"openskp: could not hide SketchUpFaceColors property: {exc}\n")
            obj.SketchUpFaceColors = [_format_face_color_key(c) for c in colors]

    if face_tags is not None and len(face_tags) == n_faces and any(face_tags):
        if "SketchUpFaceTags" not in obj.PropertiesList:
            obj.addProperty(
                "App::PropertyStringList",
                "SketchUpFaceTags",
                "SketchUp",
                "Per-face SketchUp tags (empty for Layer0 / enclosing tag); export writes them back",
            )
        obj.SketchUpFaceTags = [str(t or "") for t in face_tags]

def _brep_face_normal_tuple(brep_face):
    """Outward topological normal of ``brep_face`` at its UV midpoint, or ``None``."""
    try:
        u0, u1, v0, v1 = brep_face.ParameterRange
        n = brep_face.normalAt(0.5 * (u0 + u1), 0.5 * (v0 + v1))
        if n.Length > 1e-12:
            n.normalize()
            return (float(n.x), float(n.y), float(n.z))
    except Exception as exc:
        App.Console.PrintLog(f"openskp: could not read B-rep face normal: {exc}\n")
    return None

def _reorient_uv_record_for_face(uv_rec, brep_face):
    """Updates ``flipped`` (index 2) on a ``[front, back, flipped, skp_normal]``
    per-face UV record to match ``brep_face``'s actual normal after sewing or
    transforming (both planar faces and curved cylinder/cone/sphere faces)."""
    if uv_rec is None:
        return None
    front_e, back_e, flipped, skp_n = uv_rec
    if skp_n is not None:
        if isinstance(skp_n, (list, tuple)) and len(skp_n) == 7 and skp_n[0] == "c":
            try:
                pt_mm = App.Vector(
                    float(skp_n[1]) * INCH_TO_MM,
                    float(skp_n[2]) * INCH_TO_MM,
                    float(skp_n[3]) * INCH_TO_MM,
                )
                u, v = brep_face.Surface.parameter(pt_mm)
                bn = brep_face.normalAt(u, v)
                if bn.Length > 1e-12:
                    bn.normalize()
                    dot = bn.x * float(skp_n[4]) + bn.y * float(skp_n[5]) + bn.z * float(skp_n[6])
                    flipped = 1 if dot < 0.0 else 0
            except Exception as exc:
                App.Console.PrintLog(f"openskp: could not evaluate curved face normal for UV orientation: {exc}\n")
        else:
            bn = _brep_face_normal_tuple(brep_face)
            if bn is not None:
                dot = bn[0] * skp_n[0] + bn[1] * skp_n[1] + bn[2] * skp_n[2]
                flipped = 1 if dot < 0.0 else 0
    return [front_e, back_e, flipped, skp_n]

def _build_face_side_uv_entry(mat_id, uv_transform, proj_vec, face_normal, model, tex_ctx, curved=False):
    """Builds one face side's compact UV/material entry for ``SketchUpFaceUVsJSON``:
    - Textured: ``["t", mat_key, basis_n_or_null, uv_transform_or_null, inv_m12_or_null]``
    - Solid / unpainted: ``["s", r, g, b, a, mat_name_or_null]``
    """
    mat_key = tex_ctx["mat_id_to_key"].get(mat_id) if mat_id is not None else None
    if mat_key is not None:
        if proj_vec is not None:
            basis = [float(proj_vec[0]), float(proj_vec[1]), float(proj_vec[2])]
        elif curved:
            basis = None  # curved B-rep surface with unpositioned texture: derive basis per triangle
        elif face_normal is not None:
            basis = [float(face_normal[0]), float(face_normal[1]), float(face_normal[2])]
        else:
            basis = [0.0, 0.0, 1.0]
        uv_xf = [float(x) for x in uv_transform] if uv_transform is not None else None
        return ["t", mat_key, basis, uv_xf, None]
    mat = model.materials_by_id.get(mat_id) if mat_id is not None else None
    if mat is not None:
        r, g, b, a = _material_rgba(mat)
        mname = mat.name if mat.name else None
    else:
        r, g, b, a = _DEFAULT_FACE_RGBA
        mname = None
    return ["s", round(r, 6), round(g, 6), round(b, 6), round(a, 6), mname]

def _build_face_uv_record(face, brep_face, model, inherited_material_id, tex_ctx, curved=False):
    """Returns ``[front_entry, back_entry_or_None, flipped_int, skp_normal_or_None]``."""
    fm_id = face.material_id if face.material_id is not None else inherited_material_id
    bm_id = face.back_material_id if face.back_material_id is not None else inherited_material_id
    fp_vec = getattr(face, "uv_projection", None)
    bp_vec = getattr(face, "uv_projection_back", None)
    if fp_vec is None and bp_vec is None:
        fp_vec, bp_vec = tex_ctx["face_projections"].get(face.id, (None, None))
    fn = face.normal
    front_e = _build_face_side_uv_entry(fm_id, face.uv_transform, fp_vec, fn, model, tex_ctx, curved=curved)
    back_e = _build_face_side_uv_entry(bm_id, face.uv_transform_back, bp_vec, fn, model, tex_ctx, curved=curved)
    if back_e == front_e:
        back_e = None
    if curved:
        skp_n = None
        try:
            u0, u1, v0, v1 = brep_face.ParameterRange
            um, vm = 0.5 * (u0 + u1), 0.5 * (v0 + v1)
            pm = brep_face.Surface.value(um, vm)
            nm = brep_face.normalAt(um, vm)
            if nm.Length > 1e-12:
                nm.normalize()
                skp_n = [
                    "c",
                    float(pm.x / INCH_TO_MM),
                    float(pm.y / INCH_TO_MM),
                    float(pm.z / INCH_TO_MM),
                    float(nm.x),
                    float(nm.y),
                    float(nm.z),
                ]
        except Exception:
            skp_n = None
    else:
        skp_n = None if fn is None else (float(fn[0]), float(fn[1]), float(fn[2]))
    return _reorient_uv_record_for_face([front_e, back_e, 0, skp_n], brep_face)

def _invert_inch_m13_to_m12(m13):
    """Returns the 12-float row-major 3x4 inverse ``[r00..r22, tx, ty, tz]`` (in
    inches) of an openskp 13-element instance matrix, or ``None`` if singular."""
    s = m13[12] if len(m13) > 12 else 1.0
    m = [v * s for v in m13[:12]] if s != 1.0 else list(m13[:12])
    a, b, c, d, e, f, g, h, i = m[0:9]
    tx, ty, tz = m[9], m[10], m[11]
    det = a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g)
    if abs(det) <= 1e-15:
        return None
    inv_d = 1.0 / det
    r00, r01, r02 = (e * i - f * h) * inv_d, (c * h - b * i) * inv_d, (b * f - c * e) * inv_d
    r10, r11, r12 = (f * g - d * i) * inv_d, (a * i - c * g) * inv_d, (c * d - a * f) * inv_d
    r20, r21, r22 = (d * h - e * g) * inv_d, (b * g - a * h) * inv_d, (a * e - b * d) * inv_d
    itx = -(r00 * tx + r01 * ty + r02 * tz)
    ity = -(r10 * tx + r11 * ty + r12 * tz)
    itz = -(r20 * tx + r21 * ty + r22 * tz)
    return [r00, r01, r02, r10, r11, r12, r20, r21, r22, itx, ity, itz]

def _compose_m12(outer_m12, inner_m12):
    """Composes ``p -> outer(inner(p))`` for two 12-float 3x4 matrices."""
    if outer_m12 is None:
        return list(inner_m12) if inner_m12 is not None else None
    if inner_m12 is None:
        return list(outer_m12)
    a = outer_m12
    b = inner_m12
    return [
        a[0] * b[0] + a[1] * b[3] + a[2] * b[6],
        a[0] * b[1] + a[1] * b[4] + a[2] * b[7],
        a[0] * b[2] + a[1] * b[5] + a[2] * b[8],
        a[3] * b[0] + a[4] * b[3] + a[5] * b[6],
        a[3] * b[1] + a[4] * b[4] + a[5] * b[7],
        a[3] * b[2] + a[4] * b[5] + a[5] * b[8],
        a[6] * b[0] + a[7] * b[3] + a[8] * b[6],
        a[6] * b[1] + a[7] * b[4] + a[8] * b[7],
        a[6] * b[2] + a[7] * b[5] + a[8] * b[8],
        a[0] * b[9] + a[1] * b[10] + a[2] * b[11] + a[9],
        a[3] * b[9] + a[4] * b[10] + a[5] * b[11] + a[10],
        a[6] * b[9] + a[7] * b[10] + a[8] * b[11] + a[11],
    ]

def _apply_m12(m12, pt):
    if m12 is None:
        return pt
    x, y, z = pt
    return (
        m12[0] * x + m12[1] * y + m12[2] * z + m12[9],
        m12[3] * x + m12[4] * y + m12[5] * z + m12[10],
        m12[6] * x + m12[7] * y + m12[8] * z + m12[11],
    )

def _transform_normal_by_inv_m12(skp_n, inv_m12):
    """Maps a normal vector by ``M^{-T} = (inv_m12[:9])^T`` so front/back
    orientation stays exact under non-uniform scale, mirroring, and shear."""
    if skp_n is None or inv_m12 is None:
        return skp_n
    nx, ny, nz = skp_n
    tx = inv_m12[0] * nx + inv_m12[3] * ny + inv_m12[6] * nz
    ty = inv_m12[1] * nx + inv_m12[4] * ny + inv_m12[7] * nz
    tz = inv_m12[2] * nx + inv_m12[5] * ny + inv_m12[8] * nz
    ln = math.sqrt(tx * tx + ty * ty + tz * tz)
    if ln <= 1e-12:
        return skp_n
    return (tx / ln, ty / ln, tz / ln)

def _transform_uv_side(side_entry, step_inv_m12):
    if side_entry is None or side_entry[0] != "t" or step_inv_m12 is None:
        return side_entry
    return [side_entry[0], side_entry[1], side_entry[2], side_entry[3], _compose_m12(side_entry[4], step_inv_m12)]

def _transform_uv_records(child_uvs, m13, placed_faces):
    step_inv = _invert_inch_m13_to_m12(m13)
    s = m13[12] if len(m13) > 12 else 1.0
    fwd_m12 = [v * s for v in m13[:12]] if s != 1.0 else list(m13[:12])
    out = []
    for idx, rec in enumerate(child_uvs):
        fe, be, fl, sn = rec
        n_fe = _transform_uv_side(fe, step_inv)
        n_be = _transform_uv_side(be, step_inv)
        if isinstance(sn, (list, tuple)) and len(sn) == 7 and sn[0] == "c":
            px, py, pz = _apply_m12(fwd_m12, (float(sn[1]), float(sn[2]), float(sn[3])))
            nx, ny, nz = _transform_normal_by_inv_m12((float(sn[4]), float(sn[5]), float(sn[6])), step_inv)
            n_sn = ["c", px, py, pz, nx, ny, nz]
        else:
            n_sn = _transform_normal_by_inv_m12(sn, step_inv)
        new_rec = [n_fe, n_be, fl, n_sn]
        if idx < len(placed_faces):
            new_rec = _reorient_uv_record_for_face(new_rec, placed_faces[idx])
        out.append(new_rec)
    return out

_MAX_TEXTURE_BLOB_BYTES = 64 * 1024 * 1024

_MAX_PACK_TOTAL_BYTES = 512 * 1024 * 1024

_MAX_TEXTURE_DIMENSION = 32767

_MAX_TEXTURE_PIXELS = 64 * 1024 * 1024

_DOC_SESSION_IDS: dict = {}

_NEXT_DOC_SESSION_SEQ = 0

def _doc_uid(doc):
    global _NEXT_DOC_SESSION_SEQ
    if doc is None:
        return None
    dname = getattr(doc, "Name", "") or ""
    if not dname:
        return ("_anon", id(doc))
    tok = _DOC_SESSION_IDS.get(dname)
    if tok is None:
        _NEXT_DOC_SESSION_SEQ += 1
        tok = _NEXT_DOC_SESSION_SEQ
        _DOC_SESSION_IDS[dname] = tok
    return (dname, tok)

class _ByteBoundedCache:
    """Insertion-ordered LRU cache bounded strictly by byte size, tracking
    document ownership so closing a document evicts its cached entries (#30)."""

    def __init__(self, max_bytes):
        self.max_bytes = int(max_bytes)
        self._data = {}  # key -> (value, nbytes, set_of_doc_uids)
        self.total_bytes = 0

    def __len__(self):
        return len(self._data)

    def __contains__(self, key):
        return key in self._data

    def clear(self):
        self._data.clear()
        self.total_bytes = 0

    def get(self, key, default=None, doc_uid=None):
        entry = self._data.pop(key, None)
        if entry is None:
            return default
        val, nb, docs = entry
        if doc_uid is not None:
            docs.add(doc_uid)
        self._data[key] = (val, nb, docs)
        return val

    def put(self, key, value, nbytes, doc_uid=None):
        nb = max(1, int(nbytes))
        old = self._data.pop(key, None)
        docs = set(old[2]) if old is not None else set()
        if old is not None:
            self.total_bytes -= old[1]
        if doc_uid is not None:
            docs.add(doc_uid)
        if nb > self.max_bytes:
            return
        while self._data and self.total_bytes + nb > self.max_bytes:
            first_key = next(iter(self._data))
            _, ev_nb, _ = self._data.pop(first_key)
            self.total_bytes -= ev_nb
        self._data[key] = (value, nb, docs)
        self.total_bytes += nb

    def evict_prefix(self, prefix_tuple):
        plen = len(prefix_tuple)
        dead = [k for k in self._data if isinstance(k, tuple) and k[:plen] == prefix_tuple]
        for k in dead:
            _, nb, _ = self._data.pop(k)
            self.total_bytes -= nb

    def release_doc(self, doc_uid):
        if doc_uid is None:
            return
        dead = []
        for k, (_v, _nb, docs) in self._data.items():
            if isinstance(k, tuple) and k and k[0] == doc_uid:
                dead.append(k)
            elif doc_uid in docs:
                docs.discard(doc_uid)
                if not docs:
                    dead.append(k)
        for k in dead:
            _, nb, _ = self._data.pop(k)
            self.total_bytes -= nb

_PROCESS_TEX_CACHE = _ByteBoundedCache(32 * 1024 * 1024)

_PROCESS_MAT_CACHE = _ByteBoundedCache(4 * 1024 * 1024)

_DECODED_GL_CACHE = _ByteBoundedCache(32 * 1024 * 1024)

_STORE_UNPACK_CACHE = _ByteBoundedCache(32 * 1024 * 1024)

_ACTIVE_IMPORT_TEX_CTX_BY_DOC: dict = {}

_MAX_FACE_UV_JSON_BYTES = 512 * 1024 * 1024

_UNRESOLVED_PASTE_OBJS_BY_DOC: dict = {}

_UNRESOLVED_MISSING_KEYS_BY_DOC: dict = {}

def _is_finite_num(val):
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)

def _safe_float(val, default=0.0):
    if isinstance(val, bool):
        return float(default)
    try:
        f = float(val)
        return f if math.isfinite(f) else float(default)
    except (TypeError, ValueError):
        return float(default)

def _safe_rgba_u8_list(raw_rgba, default=(200, 200, 200, 255)):
    if not isinstance(raw_rgba, (list, tuple)) or len(raw_rgba) < 3:
        return list(default)
    r = max(0, min(255, int(round(_safe_float(raw_rgba[0], default[0])))))
    g = max(0, min(255, int(round(_safe_float(raw_rgba[1], default[1])))))
    b = max(0, min(255, int(round(_safe_float(raw_rgba[2], default[2])))))
    a = max(0, min(255, int(round(_safe_float(raw_rgba[3], default[3]))))) if len(raw_rgba) >= 4 else default[3]
    return [r, g, b, a]

def _safe_rgba_float(raw_rgba, default=_DEFAULT_FACE_RGBA):
    if not isinstance(raw_rgba, (list, tuple)) or len(raw_rgba) < 3:
        return default
    r = max(0.0, min(1.0, _safe_float(raw_rgba[0], default[0])))
    g = max(0.0, min(1.0, _safe_float(raw_rgba[1], default[1])))
    b = max(0.0, min(1.0, _safe_float(raw_rgba[2], default[2])))
    a = max(0.0, min(1.0, _safe_float(raw_rgba[3], default[3]))) if len(raw_rgba) >= 4 else default[3]
    return (r, g, b, a)

def _rgb_key(rgba):
    c = _safe_rgba_float(rgba)
    return (round(c[0] * 255), round(c[1] * 255), round(c[2] * 255))

def _clear_doc_texture_caches(doc):
    uid = _doc_uid(doc)
    if doc is not None:
        _DOC_SESSION_IDS.pop(getattr(doc, "Name", "") or "", None)
    _ACTIVE_IMPORT_TEX_CTX_BY_DOC.pop(uid, None)
    obs = _TEXTURE_DOC_OBSERVER
    if obs is not None:
        obs._forget_doc(uid)
    for cache in (
        _STORE_UNPACK_CACHE,
        _DECODED_GL_CACHE,
        _PROCESS_TEX_CACHE,
        _PROCESS_MAT_CACHE,
    ):
        cache.release_doc(uid)
    vp_mod = sys.modules.get("freecad.openskp_importer.view_providers")
    if vp_mod is not None:
        vp_mod.release_doc_coin_caches(uid, clear_all=False)
    _UNRESOLVED_PASTE_OBJS_BY_DOC.pop(uid, None)
    _UNRESOLVED_MISSING_KEYS_BY_DOC.pop(uid, None)
    try:
        remaining = [d for d in App.listDocuments().values() if _doc_uid(d) != uid]
    except Exception:
        remaining = []
    if not remaining:
        _STORE_UNPACK_CACHE.clear()
        _DECODED_GL_CACHE.clear()
        _PROCESS_TEX_CACHE.clear()
        _PROCESS_MAT_CACHE.clear()
        _UNRESOLVED_PASTE_OBJS_BY_DOC.clear()
        _UNRESOLVED_MISSING_KEYS_BY_DOC.clear()
        vp_mod = sys.modules.get("freecad.openskp_importer.view_providers")
        if vp_mod is not None:
            vp_mod.release_doc_coin_caches(uid, clear_all=True)

def _encode_rgba_png(width, height, rgba_bytes):
    """Encodes raw top-down ``RGBA8888`` bytes (`width * height * 4`) as a valid
    PNG in pure stdlib (`struct` + `zlib`), used when exporting non-PNG/JPEG or
    colorized textures through `openskp.create.add_texture_material`."""
    import struct
    import zlib

    stride = width * 4
    rows = [b"\x00" + rgba_bytes[y * stride : (y + 1) * stride] for y in range(height)]
    raw = b"".join(rows)

    def _chunk(tag, payload):
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", int(width), int(height), 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw, 6))
        + _chunk(b"IEND", b"")
    )

def _apply_sketchup_colorize_rgba(rgba_u8, target_rgb, colorize_type):
    """Applies SketchUp's HLS colorize transform (`colorize_type` 0 = hue/L/S
    shift, 1 = monochrome tint toward `target_rgb`) to an `(H, W, 4)` `uint8`
    RGBA array, matching `SUTextureGetColorizedImageRep`."""
    import colorsys
    import numpy as np

    arr = np.asarray(rgba_u8, dtype=np.uint8)
    if arr.size == 0:
        return arr
    rgb_u8 = arr[..., :3]
    avg_r = int(rgb_u8[..., 0].mean()) / 255.0
    avg_g = int(rgb_u8[..., 1].mean()) / 255.0
    avg_b = int(rgb_u8[..., 2].mean()) / 255.0
    avg_h, avg_l, avg_s = colorsys.rgb_to_hls(avg_r, avg_g, avg_b)
    tgt_h, tgt_l, tgt_s = colorsys.rgb_to_hls(
        target_rgb[0] / 255.0, target_rgb[1] / 255.0, target_rgb[2] / 255.0
    )

    rgb = rgb_u8.astype(np.float64) / 255.0
    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    cmax = np.maximum(np.maximum(r, g), b)
    cmin = np.minimum(np.minimum(r, g), b)
    rng = cmax - cmin
    l = 0.5 * (cmax + cmin)
    s = np.zeros_like(l)
    nz = rng > 1e-12
    low = nz & (l <= 0.5)
    high = nz & (l > 0.5)
    s[low] = rng[low] / (cmax[low] + cmin[low])
    s[high] = rng[high] / (2.0 - cmax[high] - cmin[high])

    if int(colorize_type or 0) == 0:
        h = np.zeros_like(l)
        rc = np.zeros_like(l)
        gc = np.zeros_like(l)
        bc = np.zeros_like(l)
        rc[nz] = (cmax[nz] - r[nz]) / rng[nz]
        gc[nz] = (cmax[nz] - g[nz]) / rng[nz]
        bc[nz] = (cmax[nz] - b[nz]) / rng[nz]
        mr = nz & (r == cmax)
        mg = nz & ~mr & (g == cmax)
        mb = nz & ~mr & ~mg
        h[mr] = bc[mr] - gc[mr]
        h[mg] = 2.0 + rc[mg] - bc[mg]
        h[mb] = 4.0 + gc[mb] - rc[mb]
        h = (h / 6.0) % 1.0
        nh = (h + (tgt_h - avg_h)) % 1.0
    else:
        nh = np.full_like(l, tgt_h)

    nl = np.clip(l + (tgt_l - avg_l), 0.0, 1.0)
    ns = np.clip(s + (tgt_s - avg_s), 0.0, 1.0)

    m2 = np.where(nl <= 0.5, nl * (1.0 + ns), nl + ns - nl * ns)
    m1 = 2.0 * nl - m2

    def _hue_to_ch(hue):
        hue = hue % 1.0
        res = np.full_like(hue, m1)
        c1 = hue < (1.0 / 6.0)
        c2 = (~c1) & (hue < 0.5)
        c3 = (~c1) & (~c2) & (hue < (2.0 / 3.0))
        res[c1] = m1[c1] + (m2[c1] - m1[c1]) * hue[c1] * 6.0
        res[c2] = m2[c2]
        res[c3] = m1[c3] + (m2[c3] - m1[c3]) * ((2.0 / 3.0) - hue[c3]) * 6.0
        return res

    achrom = ns <= 1e-12
    nr = np.where(achrom, nl, _hue_to_ch(nh + 1.0 / 3.0))
    ng = np.where(achrom, nl, _hue_to_ch(nh))
    nb = np.where(achrom, nl, _hue_to_ch(nh - 1.0 / 3.0))

    out = np.empty_like(arr)
    out[..., 0] = np.clip(np.rint(nr * 255.0), 0, 255).astype(np.uint8)
    out[..., 1] = np.clip(np.rint(ng * 255.0), 0, 255).astype(np.uint8)
    out[..., 2] = np.clip(np.rint(nb * 255.0), 0, 255).astype(np.uint8)
    out[..., 3] = arr[..., 3]
    return out

def _sniff_qt_image_format(raw_bytes, filename=""):
    head = raw_bytes[:16]
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if head[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if head[:2] == b"BM":
        return "bmp"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return "tiff"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[:4] in (b"DDS ", b"8BPS") or head[:8] == b"\x00\x00\x00\x0cjP  ":
        return None
    if b"TRUEVISION-XFILE" in raw_bytes[-26:]:
        return "tga"
    ext = filename.replace("\\", "/").rsplit("/", 1)[-1].rsplit(".", 1)[-1].lower() if "." in filename else ""
    return {
        "tga": "tga",
        "tif": "tiff",
        "tiff": "tiff",
        "webp": "webp",
        "gif": "gif",
        "bmp": "bmp",
        "png": "png",
        "jpg": "jpeg",
        "jpeg": "jpeg",
    }.get(ext)

def _decode_qimage_rgba(raw_bytes, filename=""):
    """Decodes ``raw_bytes`` via ``PySide.QtGui.QImageReader`` into ``(w, h, rgba_bytes)``
    (top-down ``RGBA8888``), checking ``QImageReader.size()`` first (width and height
    up to 32,767) and returning ``None`` if unreadable or out of bounds."""
    if not raw_bytes or len(raw_bytes) > _MAX_TEXTURE_BLOB_BYTES:
        return None
    qt_fmt = _sniff_qt_image_format(raw_bytes, filename or "")
    if not qt_fmt:
        return None
    try:
        from PySide import QtCore, QtGui
    except Exception:
        return None

    try:
        qbuf = QtCore.QBuffer()
        qbuf.setData(raw_bytes)
        qbuf.open(QtCore.QIODevice.ReadOnly)
        fmt_ba = QtCore.QByteArray(qt_fmt.encode("ascii"))
        rdr = None
        try:
            rdr = QtGui.QImageReader(qbuf, fmt_ba)
            if hasattr(rdr, "setAllocationLimit"):
                rdr.setAllocationLimit(256)
            if not rdr.canRead():
                return None
            sz = rdr.size()
            if sz.isValid():
                sw, sh = sz.width(), sz.height()
                if (
                    sw <= 0
                    or sh <= 0
                    or sw > _MAX_TEXTURE_DIMENSION
                    or sh > _MAX_TEXTURE_DIMENSION
                    or sw * sh > _MAX_TEXTURE_PIXELS
                ):
                    return None
            qimg = rdr.read()
        finally:
            if rdr is not None:
                del rdr
            qbuf.close()
            del fmt_ba
            del qbuf
        if qimg is None or qimg.isNull():
            return None
        w, h = qimg.width(), qimg.height()
        if (
            w <= 0
            or h <= 0
            or w > _MAX_TEXTURE_DIMENSION
            or h > _MAX_TEXTURE_DIMENSION
            or w * h > _MAX_TEXTURE_PIXELS
        ):
            return None
        qimg = qimg.convertToFormat(QtGui.QImage.Format_RGBA8888)
        bpl = qimg.bytesPerLine()
        buf = qimg.constBits()
        raw = buf.tobytes() if hasattr(buf, "tobytes") else bytes(buf)
        if bpl == w * 4:
            rgba = raw[: w * h * 4]
        else:
            rgba = b"".join(raw[row * bpl : row * bpl + w * 4] for row in range(h))
        return w, h, rgba
    except Exception:
        return None

def _validate_qimage_header_and_decode(raw_bytes, filename=""):
    """Validates ``raw_bytes`` once during ``_prepare_model_textures`` without
    retaining decoded RGBA buffers in memory."""
    res = _decode_qimage_rgba(raw_bytes, filename)
    return res is not None

def _decode_gl_texture_tuple(tex_id, raw_bytes, mat_info, doc_uid=None):
    """Returns ``(w, h, nc, gl_bottom_up_bytes)`` ready for
    ``coin.SoTexture2().image.setValue(SbVec2s(w, h), nc, gl_bytes)``, or
    ``None`` when decoding fails."""
    import numpy as np

    if not isinstance(tex_id, str) or not tex_id or not isinstance(mat_info, dict):
        return None
    colorized = bool(mat_info.get("colorized", False))
    ctype = int(_safe_float(mat_info.get("colorize_type", 0), 0.0))
    rgba_col = _safe_rgba_u8_list(mat_info.get("rgba"), default=(255, 255, 255, 255))
    ckey = (
        tex_id,
        colorized,
        ctype if colorized else 0,
        tuple(rgba_col[:3]) if colorized else (255, 255, 255),
    )
    hit = _DECODED_GL_CACHE.get(ckey, doc_uid=doc_uid)
    if hit is not None:
        return hit
    fname_raw = mat_info.get("filename", "")
    decoded = _decode_qimage_rgba(raw_bytes, fname_raw if isinstance(fname_raw, str) else "")
    if decoded is None:
        return None
    w, h, rgba_top_down = decoded
    arr = np.frombuffer(rgba_top_down, dtype=np.uint8).reshape((h, w, 4))
    if colorized:
        arr = _apply_sketchup_colorize_rgba(arr, rgba_col[:3], ctype)
    # SketchUp V=0 is the bottom of the image; OpenGL row 0 is also V=0.
    arr_gl = np.ascontiguousarray(arr[::-1, :, :])
    has_cutout = bool(np.any(arr_gl[..., 3] < 255))
    opacity = max(0.0, min(1.0, _safe_float(mat_info.get("opacity", 1.0), 1.0)))
    if has_cutout or opacity < 1.0 - 1e-6:
        gl_bytes = arr_gl.tobytes()
        res = (w, h, 4, gl_bytes)
    else:
        gl_bytes = np.ascontiguousarray(arr_gl[..., :3]).tobytes()
        res = (w, h, 3, gl_bytes)
    _DECODED_GL_CACHE.put(ckey, res, len(gl_bytes), doc_uid=doc_uid)
    return res

def _extract_face_projections(filepath, model):
    """Returns ``{face_id: (front_proj_vec_or_None, back_proj_vec_or_None)}`` for
    faces with projected/draped textures (#30):
    - Uses ``Face.uv_projection`` / ``uv_projection_back`` directly if exposed
      by a newer ``openskp`` release.
    - Otherwise reads ``CFaceTextureCoords`` ``ks[9:12]`` / ``ks[21:24]`` in
      classic pre-2021 files (only when ``uv_projected`` is set) and ``DC05``
      ``1427``/``1627`` in 2021+ VFF ``model.dat`` (only when ``1027`` exists).
    """
    from openskp.model import Face

    face_fields = getattr(Face, "__dataclass_fields__", {})
    if "uv_projection" in face_fields:
        out = {}
        for defn in [model.root, *model.definitions.values()]:
            for f in defn.faces.values():
                fp = getattr(f, "uv_projection", None)
                bp = getattr(f, "uv_projection_back", None)
                if fp is not None or bp is not None:
                    out[f.id] = (fp, bp)
        return out

    if not filepath or not os.path.isfile(filepath):
        return {}

    import struct
    import zipfile

    if zipfile.is_zipfile(filepath):
        try:
            with zipfile.ZipFile(filepath, "r") as zf:
                zinfo = zf.getinfo("model.dat")
                if zinfo.file_size > _MAX_PACK_TOTAL_BYTES:
                    return {}
                with zf.open(zinfo, "r") as zfh:
                    md = zfh.read(_MAX_PACK_TOTAL_BYTES + 1)
                if len(md) > _MAX_PACK_TOTAL_BYTES:
                    return {}
        except Exception:
            return {}
        if b"\x10\x27" not in md:
            return {}
        from openskp import _core

        def _find_tlv(seq, tag_hex):
            for t, body in seq:
                if t == tag_hex:
                    return body
            return None

        out = {}
        pos = 0
        n = len(md)
        while True:
            j = md.find(b"\xdc\x05", pos)
            if j < 0:
                break
            pos = j + 1
            if j + 12 > n:
                continue
            ln = struct.unpack_from("<I", md, j + 2)[0]
            if ln < 20 or j + 6 + ln > n:
                continue
            dc_body = md[j + 6 : j + 6 + ln]
            if dc_body[0:2] != b"\xde\x05" or b"\x10\x27" not in dc_body:
                continue
            de_len = struct.unpack_from("<I", dc_body, 2)[0]
            if 6 + de_len > len(dc_body):
                continue
            f_id = _core.parse_var_int(dc_body, 6, de_len)
            dd05 = _find_tlv(_core._tlv_flat(dc_body), "DD05")
            b136 = _find_tlv(_core._tlv_flat(dd05), "B136") if dd05 else None
            b236 = _find_tlv(_core._tlv_flat(b136), "B236") if b136 else None
            t1027 = _find_tlv(_core._tlv_flat(b236), "1027") if b236 else None
            if t1027 is None:
                continue
            sides = _core._tlv_flat(t1027)
            p_vecs = []
            for side_tag in ("1127", "1227"):
                sbody = _find_tlv(sides, side_tag)
                t1327 = _find_tlv(_core._tlv_flat(sbody), "1327") if sbody else None
                pvec = None
                if t1327 is not None:
                    sub = _core._tlv_flat(t1327)
                    t1427 = _find_tlv(sub, "1427")
                    t1627 = _find_tlv(sub, "1627")
                    flags = struct.unpack_from("<I", t1427, 0)[0] if t1427 and len(t1427) >= 4 else 0
                    if (flags & 2) and t1627 and len(t1627) == 24:
                        cand = struct.unpack("<3d", t1627)
                        if cand[0] * cand[0] + cand[1] * cand[1] + cand[2] * cand[2] > 1e-18:
                            pvec = cand
                p_vecs.append(pvec)
            if p_vecs[0] is not None or p_vecs[1] is not None:
                out[f_id] = (p_vecs[0], p_vecs[1])
        return out

    has_any_proj = any(
        getattr(f, "uv_projected", False) or getattr(f, "uv_projected_back", False)
        for defn in [model.root, *model.definitions.values()]
        for f in defn.faces.values()
    )
    if not has_any_proj:
        return {}

    try:
        from openskp import legacy

        orig_ftc = legacy._READERS.get("CFaceTextureCoords")
        if orig_ftc is None:
            return {}

        def _ftc_with_proj(ar, r):
            pos0 = r.pos
            legacy._preamble(ar, r)
            r.u32()
            ks = r.f64s(24)
            r.pos = pos0
            res = orig_ftc(ar, r)
            res["_front_proj_vec"] = tuple(ks[9:12]) if res.get("front_projected") else None
            res["_back_proj_vec"] = tuple(ks[21:24]) if res.get("back_projected") else None
            return res

        raw_bytes = open(filepath, "rb").read()
        legacy._READERS["CFaceTextureCoords"] = _ftc_with_proj
        try:
            ar, _root, _layers, _materials = legacy._walk(raw_bytes)
        finally:
            legacy._READERS["CFaceTextureCoords"] = orig_ftc

        face_projs = {}
        for s, ent in ar.slots.items():
            if ent[0] == "obj" and ent[1] == "CFace" and isinstance(ent[2], dict):
                attrs = ent[2].get("attrs")
                if isinstance(attrs, dict):
                    for _cn, cv in attrs.get("children", ()):
                        if isinstance(cv, dict) and cv.get("k") == "ftc":
                            fp = cv.get("_front_proj_vec")
                            bp = cv.get("_back_proj_vec")
                            if fp is not None or bp is not None:
                                face_projs[s] = (fp, bp)
        return face_projs
    except Exception:
        return {}
    return {}

def _describe_image_format(data, filename=""):
    """Returns a short format name for unreadable texture bytes (from header
    magic bytes, falling back to the filename extension)."""
    head = data[:16]
    if head[:4] in (b"II*\x00", b"MM\x00*"):
        return "TIFF"
    if head[:2] == b"BM":
        return "BMP"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "GIF"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "WebP"
    if head[:4] == b"8BPS":
        return "PSD"
    if head[:4] == b"DDS ":
        return "DDS"
    if head[:8] == b"\x00\x00\x00\x0cjP  ":
        return "JPEG 2000"
    if b"TRUEVISION-XFILE" in data[-26:]:
        return "TGA"
    ext = (
        filename.replace("\\", "/").rsplit("/", 1)[-1].rsplit(".", 1)[-1]
        if "." in filename
        else ""
    )
    return ext.upper() if 0 < len(ext) <= 5 else "an unrecognized format"

def _prepare_model_textures(model, filepath, stats, doc=None):
    """Validates and deduplicates all textured materials referenced in ``model``
    once per import (`textures=True`, #30). Any unreadable or corrupt texture is
    counted in ``stats['textures_failed']`` and reported once without stopping
    the import; affected faces fall back to solid ``DiffuseColor``."""
    import hashlib
    import json

    doc_uid = _doc_uid(doc)
    used_mat_ids = set()
    for defn in [model.root, *model.definitions.values()]:
        for f in defn.faces.values():
            if f.material_id is not None:
                used_mat_ids.add(f.material_id)
            if f.back_material_id is not None:
                used_mat_ids.add(f.back_material_id)
        for inst in defn.instances:
            if inst.material_id is not None:
                used_mat_ids.add(inst.material_id)

    tex_blobs = {}
    failed_tex_ids = {}
    failed_details = []
    mat_entries = {}
    mat_id_to_key = {}
    seen_mat_obj_to_key = {}

    for mid in sorted(used_mat_ids):
        mat = model.materials_by_id.get(mid)
        if mat is None or mat.texture is None:
            continue
        if id(mat) in seen_mat_obj_to_key:
            mapped = seen_mat_obj_to_key[id(mat)]
            if mapped is not None:
                mat_id_to_key[mid] = mapped
            continue

        raw_data = mat.texture.data
        fname = mat.texture.filename or ""
        if not raw_data:
            seen_mat_obj_to_key[id(mat)] = None
            stats["textures_failed"] += 1
            failed_details.append(f"{mat.name or '(unnamed)'} (empty image data)")
            continue

        tex_id = hashlib.sha256(raw_data).hexdigest()[:24]
        if tex_id in failed_tex_ids:
            seen_mat_obj_to_key[id(mat)] = None
            stats["textures_failed"] += 1
            failed_details.append(f"{mat.name or '(unnamed)'} ({failed_tex_ids[tex_id]})")
            continue

        if tex_id not in tex_blobs:
            if not _validate_qimage_header_and_decode(raw_data, fname):
                fmt = _describe_image_format(raw_data, fname)
                failed_tex_ids[tex_id] = fmt
                seen_mat_obj_to_key[id(mat)] = None
                stats["textures_failed"] += 1
                failed_details.append(f"{mat.name or '(unnamed)'} ({fmt})")
                continue
            tex_blobs[tex_id] = raw_data
            _PROCESS_TEX_CACHE.put(tex_id, raw_data, len(raw_data), doc_uid=doc_uid)

        r, g, b, a = mat.color
        opacity = (a / 255.0) * mat.transparency
        tw = float(mat.texture.width) if mat.texture.width and mat.texture.width > 1e-9 else 1.0
        th = float(mat.texture.height) if mat.texture.height and mat.texture.height > 1e-9 else 1.0
        m_sig = f"{mat.name}:{r},{g},{b},{a}:{opacity:.6f}:{tex_id}:{tw:.6f}:{th:.6f}:{int(mat.colorized)}:{mat.colorize_type}"
        mat_key = "m_" + hashlib.sha256(m_sig.encode("utf-8")).hexdigest()[:16]
        entry = {
            "name": mat.name or f"Material_{mid}",
            "rgba": [int(r), int(g), int(b), int(a)],
            "opacity": float(opacity),
            "tex_id": tex_id,
            "filename": os.path.basename(fname.replace("\\", "/")),
            "tile_w": tw,
            "tile_h": th,
            "colorized": bool(mat.colorized),
            "colorize_type": int(mat.colorize_type or 0),
        }
        mat_entries[mat_key] = entry
        _PROCESS_MAT_CACHE.put(mat_key, entry, len(json.dumps(entry)), doc_uid=doc_uid)
        seen_mat_obj_to_key[id(mat)] = mat_key
        mat_id_to_key[mid] = mat_key

    stats["textures_loaded"] = len(tex_blobs)
    stats["textured_materials"] = len(mat_entries)
    if failed_details:
        stats["_failed_texture_details"] = failed_details

    face_projections = _extract_face_projections(filepath, model) if mat_entries else {}
    ctx = {
        "doc_uid": doc_uid,
        "tex_blobs": tex_blobs,
        "mat_entries": mat_entries,
        "mat_id_to_key": mat_id_to_key,
        "face_projections": face_projections,
        "store_looked_up": False,
        "store_obj": None,
        "used_mats": {},
        "used_blobs": {},
        "defer_pack_write": True,
    }
    if doc_uid is not None:
        _ACTIVE_IMPORT_TEX_CTX_BY_DOC[doc_uid] = ctx
    return ctx

class _LazyZipBlobMap:
    """Read-only mapping backed by a ``ZIP_STORED`` ``TexturePack`` on disk for
    large texture packs (> ``_STORE_UNPACK_CACHE.max_bytes``), reading individual
    blobs on demand without holding the entire pack in Python memory."""

    def __init__(self, pack_path, member_by_tid):
        self._pack_path = pack_path
        self._member_by_tid = dict(member_by_tid)

    def __len__(self):
        return len(self._member_by_tid)

    def __contains__(self, tid):
        return tid in self._member_by_tid

    def keys(self):
        return self._member_by_tid.keys()

    def get(self, tid, default=None):
        import zipfile

        zn = self._member_by_tid.get(tid)
        if zn is None or not os.path.isfile(self._pack_path):
            return default
        try:
            with zipfile.ZipFile(self._pack_path, "r") as zf:
                zinfo = zf.getinfo(zn)
                if zinfo.file_size > _MAX_TEXTURE_BLOB_BYTES:
                    return default
                with zf.open(zinfo, "r") as zfh:
                    data = zfh.read(_MAX_TEXTURE_BLOB_BYTES + 1)
                if len(data) > _MAX_TEXTURE_BLOB_BYTES:
                    return default
                return data
        except Exception:
            return default

    def __getitem__(self, tid):
        val = self.get(tid, None)
        if val is None:
            raise KeyError(tid)
        return val

    def items(self):
        for tid in self._member_by_tid:
            val = self.get(tid, None)
            if val is not None:
                yield tid, val

def _has_active_transaction(doc):
    """Returns True if ``doc`` (or FreeCAD globally) already has an open or
    in-progress undo/redo transaction, so the observer never splits or commits
    a caller's transaction."""
    if doc is None:
        return False
    for attr in ("HasPendingTransaction", "Transacting"):
        val = getattr(doc, attr, None)
        if callable(val):
            try:
                val = val()
            except Exception:
                val = False
        if val:
            return True
    try:
        active = App.getActiveTransaction()
        if active and active[0]:
            return True
    except Exception as exc:
        App.Console.PrintLog(f"openskp: could not query active transaction: {exc}\n")
    return False


def _purge_touched(obj):
    """Clears ``Touched`` / ``Recompute`` state on an object whose ``execute()``
    is a no-op so observer-driven links leave the document clean."""
    if obj is None:
        return
    purge = getattr(obj, "purgeTouched", None)
    if callable(purge):
        try:
            purge()
        except Exception as exc:
            App.Console.PrintLog(f"openskp: could not purge touched state: {exc}\n")


def _notify_texture_store_updated(store_fp):
    """Resolves any unresolved pasted objects in ``store_fp``'s document and
    refreshes waiting GUI ViewProviders.

    Must only be called outside ``execute()`` and ``onChanged()`` (for example
    from :class:`_TextureDocumentObserver`)."""
    if store_fp is None:
        return
    doc = getattr(store_fp, "Document", None)
    if doc is None:
        return
    uid = _doc_uid(doc)
    if uid is not None:
        if uid in _ACTIVE_IMPORT_TEX_CTX_BY_DOC:
            return
        _UNRESOLVED_MISSING_KEYS_BY_DOC.pop(uid, None)
    obs = _TEXTURE_DOC_OBSERVER
    if obs is not None:
        obs._flush_doc(doc, force_store_updated=True)
        return
    _sync_pasted_textures_for_document(doc, use_transaction=True)
    if App.GuiUp:
        from . import view_providers

        view_providers.notify_store_view_providers(store_fp)


class _TextureStoreProxy:
    """Document-wide texture store (`OpenSKPTextures`), storing each unique
    texture image's raw bytes once per document in `TexturePack`."""

    def __init__(self, fp=None):
        _ensure_texture_doc_observer()

    def execute(self, fp):
        """No-op: texture data is stored, not computed."""
        return None

    def onChanged(self, fp, prop):
        """No-op: store updates are observed outside ``onChanged`` by
        :class:`_TextureDocumentObserver`."""
        return None

    def onDocumentRestored(self, fp):
        _ensure_texture_doc_observer()
        if App.GuiUp:
            from . import view_providers

            view_providers.attach_store_view_provider(fp)

    def dumps(self):
        return {}

    def loads(self, state):
        _ensure_texture_doc_observer()
        return None

def _parse_materials_json_dict(raw_mats):
    import json

    if not raw_mats or not isinstance(raw_mats, str) or len(raw_mats) > 16 * 1024 * 1024:
        return {}
    try:
        parsed = json.loads(raw_mats)
    except Exception:
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {k: v for k, v in parsed.items() if isinstance(k, str) and isinstance(v, dict)}

def _read_store_pack(store_obj):
    """Returns ``(materials_dict, tex_blobs_mapping)`` from ``store_obj``, keeping
    at most the single newest unpacked version per store in ``_STORE_UNPACK_CACHE``."""
    import json
    import zipfile

    if store_obj is None:
        return {}, {}
    doc_uid = _doc_uid(getattr(store_obj, "Document", None))
    store_key = (doc_uid, getattr(store_obj, "Name", "") or str(id(store_obj)))
    raw_mats = getattr(store_obj, "MaterialsJSON", "") or ""
    pack_path = getattr(store_obj, "TexturePack", "") or ""
    mtime = 0
    fsize = 0
    if pack_path and os.path.isfile(pack_path):
        try:
            st = os.stat(pack_path)
            mtime = st.st_mtime_ns
            fsize = st.st_size
        except OSError:
            mtime = 0
            fsize = 0
    pack_sig = (pack_path, mtime, fsize, len(raw_mats), hash(raw_mats))
    cached = _STORE_UNPACK_CACHE.get(store_key, doc_uid=doc_uid)
    if cached is not None and cached[0] == pack_sig:
        return cached[1], cached[2]

    mats = _parse_materials_json_dict(raw_mats)
    for mk, mv in mats.items():
        _PROCESS_MAT_CACHE.put(mk, mv, len(json.dumps(mv)), doc_uid=doc_uid)

    if not (pack_path and os.path.isfile(pack_path)):
        _STORE_UNPACK_CACHE.put(store_key, (pack_sig, mats, {}), max(1, len(raw_mats)), doc_uid=doc_uid)
        return mats, {}

    blobs = {}
    member_by_tid = {}
    total_unpacked = 0
    use_lazy = fsize > _STORE_UNPACK_CACHE.max_bytes
    try:
        with zipfile.ZipFile(pack_path, "r") as zf:
            infos = [zi for zi in zf.infolist() if not zi.is_dir()]
            sum_decl = sum(max(0, zi.file_size) for zi in infos)
            if sum_decl > _MAX_PACK_TOTAL_BYTES:
                use_lazy = True
            elif sum_decl > _STORE_UNPACK_CACHE.max_bytes:
                use_lazy = True
            for zi in infos:
                if zi.file_size > _MAX_TEXTURE_BLOB_BYTES:
                    continue
                tid = os.path.splitext(os.path.basename(zi.filename))[0]
                if not tid:
                    continue
                if use_lazy:
                    member_by_tid[tid] = zi.filename
                else:
                    if total_unpacked + zi.file_size > _MAX_PACK_TOTAL_BYTES:
                        continue
                    with zf.open(zi, "r") as zfh:
                        data = zfh.read(_MAX_TEXTURE_BLOB_BYTES + 1)
                    if len(data) > _MAX_TEXTURE_BLOB_BYTES:
                        continue
                    blobs[tid] = data
                    total_unpacked += len(data)
                    _PROCESS_TEX_CACHE.put(tid, data, len(data), doc_uid=doc_uid)
    except Exception:
        blobs = {}
        member_by_tid = {}

    if use_lazy:
        lazy_map = _LazyZipBlobMap(pack_path, member_by_tid)
        _STORE_UNPACK_CACHE.put(
            store_key,
            (pack_sig, mats, lazy_map),
            max(1, len(raw_mats) + len(member_by_tid) * 64),
            doc_uid=doc_uid,
        )
        return mats, lazy_map

    _STORE_UNPACK_CACHE.put(
        store_key,
        (pack_sig, mats, blobs),
        max(1, len(raw_mats) + total_unpacked),
        doc_uid=doc_uid,
    )
    return mats, blobs

def _write_store_pack(store_obj, mats_dict, blobs_dict):
    import json
    import tempfile
    import zipfile

    doc_uid = _doc_uid(getattr(store_obj, "Document", None))
    store_key = (doc_uid, getattr(store_obj, "Name", "") or str(id(store_obj)))
    raw_mats_str = json.dumps(mats_dict, separators=(",", ":"))
    store_obj.MaterialsJSON = raw_mats_str
    fd, tmp_zip = tempfile.mkstemp(suffix=".zip")
    try:
        with os.fdopen(fd, "wb") as fh:
            with zipfile.ZipFile(fh, "w", compression=zipfile.ZIP_STORED) as zf:
                for tid in sorted(blobs_dict.keys()):
                    raw = blobs_dict[tid]
                    if raw is not None and len(raw) <= _MAX_TEXTURE_BLOB_BYTES:
                        zf.writestr(f"{tid}.bin", raw)
        store_obj.TexturePack = tmp_zip
    finally:
        try:
            os.remove(tmp_zip)
        except OSError:
            pass

    _STORE_UNPACK_CACHE.evict_prefix(store_key)
    pack_path = getattr(store_obj, "TexturePack", "") or ""
    if pack_path and os.path.isfile(pack_path):
        try:
            st = os.stat(pack_path)
            pack_sig = (pack_path, st.st_mtime_ns, st.st_size, len(raw_mats_str), hash(raw_mats_str))
            if st.st_size <= _STORE_UNPACK_CACHE.max_bytes and isinstance(blobs_dict, dict):
                plain_blobs = dict(blobs_dict)
                nb = len(raw_mats_str) + sum(len(v) for v in plain_blobs.values())
                _STORE_UNPACK_CACHE.put(store_key, (pack_sig, dict(mats_dict), plain_blobs), max(1, nb), doc_uid=doc_uid)
            else:
                members = {tid: f"{tid}.bin" for tid in blobs_dict.keys()}
                lazy_map = _LazyZipBlobMap(pack_path, members)
                _STORE_UNPACK_CACHE.put(
                    store_key,
                    (pack_sig, dict(mats_dict), lazy_map),
                    max(1, len(raw_mats_str) + len(members) * 64),
                    doc_uid=doc_uid,
                )
        except OSError:
            pass

def _find_or_create_empty_texture_store(doc):
    for obj in doc.Objects:
        if getattr(obj, "IsSketchUpTextureStore", False):
            return obj
    store = doc.addObject("App::FeaturePython", "OpenSKPTextures")
    store.Label = translate("OpenSKP", "SketchUp textures")
    store.addProperty(
        "App::PropertyBool",
        "IsSketchUpTextureStore",
        "SketchUp",
        "Holds deduplicated texture images shared across SketchUp objects in this document",
    )
    store.IsSketchUpTextureStore = True
    store.addProperty(
        "App::PropertyFileIncluded",
        "TexturePack",
        "SketchUp",
        "Packed SketchUp texture images (each image stored once per document)",
    )
    store.addProperty(
        "App::PropertyString",
        "MaterialsJSON",
        "SketchUp",
        "SketchUp textured material descriptors",
    )
    for hidden_prop in ("IsSketchUpTextureStore", "MaterialsJSON"):
        try:
            store.setEditorMode(hidden_prop, 2)
        except Exception as exc:
            App.Console.PrintLog(f"openskp: could not hide texture store property {hidden_prop}: {exc}\n")
    store.Proxy = _TextureStoreProxy()
    store.Visibility = False
    if App.GuiUp:
        from . import view_providers

        view_providers.attach_store_view_provider(store)
    return store

def _ensure_document_texture_store(doc, tex_blobs, mat_entries):
    """Returns ``doc``'s single ``OpenSKPTextures`` object, merging deduplicated
    images when called outside an active batch import (e.g. cross-doc paste)."""
    store = _find_or_create_empty_texture_store(doc)
    if getattr(store, "TexturePack", "") or getattr(store, "MaterialsJSON", ""):
        existing_mats, existing_blobs_map = _read_store_pack(store)
        merged_mats = dict(existing_mats)
        merged_blobs = dict(existing_blobs_map.items())
    else:
        merged_mats = {}
        merged_blobs = {}
    changed = False
    for mk, mv in mat_entries.items():
        if mk not in merged_mats:
            merged_mats[mk] = mv
            changed = True
        tid = mv.get("tex_id")
        if tid and tid not in merged_blobs and tid in tex_blobs:
            merged_blobs[tid] = tex_blobs[tid]
            changed = True
    if changed or not getattr(store, "TexturePack", ""):
        _write_store_pack(store, merged_mats, merged_blobs)
    uid = _doc_uid(doc)
    if uid is not None:
        _UNRESOLVED_MISSING_KEYS_BY_DOC.pop(uid, None)
    return store

def _acquire_import_texture_store(doc, tex_ctx, needed_blobs, needed_mats):
    """Searches/creates ``doc``'s ``OpenSKPTextures`` once per import and batches
    ``needed_blobs`` / ``needed_mats`` in memory so ``TexturePack`` is written
    once at the end of ``import_skp`` instead of once per object."""
    if not tex_ctx.get("store_looked_up"):
        tex_ctx["store_obj"] = _find_or_create_empty_texture_store(doc)
        tex_ctx["store_looked_up"] = True
    tex_ctx["used_mats"].update(needed_mats)
    tex_ctx["used_blobs"].update(needed_blobs)
    return tex_ctx["store_obj"]

def _finalize_import_texture_store(doc, tex_ctx):
    if tex_ctx is None:
        return
    store = tex_ctx.get("store_obj")
    used_mats = tex_ctx.get("used_mats") or {}
    used_blobs = tex_ctx.get("used_blobs") or {}
    if store is None or (not used_mats and not used_blobs):
        return
    if getattr(store, "TexturePack", "") or getattr(store, "MaterialsJSON", ""):
        existing_mats, existing_blobs_map = _read_store_pack(store)
        merged_mats = dict(existing_mats)
        merged_blobs = dict(existing_blobs_map.items())
    else:
        merged_mats = {}
        merged_blobs = {}
    changed = False
    for mk, mv in used_mats.items():
        if mk not in merged_mats:
            merged_mats[mk] = mv
            changed = True
    for tid, raw in used_blobs.items():
        if tid not in merged_blobs:
            merged_blobs[tid] = raw
            changed = True
    if changed or not getattr(store, "TexturePack", ""):
        _write_store_pack(store, merged_mats, merged_blobs)
    uid = _doc_uid(doc)
    if uid is not None:
        _UNRESOLVED_MISSING_KEYS_BY_DOC.pop(uid, None)

def _resolve_object_materials_and_blobs(fp):
    """Returns ``(mats_dict, blobs_mapping)`` for a textured ``Part::FeaturePython``
    from an active import context or its linked ``OpenSKPTextures`` store."""
    doc = getattr(fp, "Document", None)
    doc_uid = _doc_uid(doc)
    active_ctx = _ACTIVE_IMPORT_TEX_CTX_BY_DOC.get(doc_uid) if doc_uid is not None else None
    store = getattr(fp, "SketchUpTextureStore", None)
    if active_ctx is not None and (not getattr(store, "TexturePack", "")):
        return active_ctx["mat_entries"], active_ctx["tex_blobs"]
    mats, blobs = _read_store_pack(store)
    return mats, blobs

def _valid_face_uv_side(side):
    if not isinstance(side, (list, tuple)) or len(side) < 5:
        return False
    kind = side[0]
    if kind == "t":
        if not isinstance(side[1], str) or not side[1]:
            return False
        b_raw, uv_xf, inv_m12 = side[2], side[3], side[4]
        if b_raw is not None and (
            not isinstance(b_raw, (list, tuple)) or len(b_raw) != 3 or not all(_is_finite_num(v) for v in b_raw)
        ):
            return False
        if uv_xf is not None and (
            not isinstance(uv_xf, (list, tuple)) or len(uv_xf) != 9 or not all(_is_finite_num(v) for v in uv_xf)
        ):
            return False
        if inv_m12 is not None and (
            not isinstance(inv_m12, (list, tuple)) or len(inv_m12) != 12 or not all(_is_finite_num(v) for v in inv_m12)
        ):
            return False
        return True
    if kind == "s":
        if not all(_is_finite_num(v) for v in side[1:5]):
            return False
        if len(side) >= 6 and side[5] is not None and not isinstance(side[5], str):
            return False
        return True
    return False

def _parse_face_uvs_payload(raw_uv):
    import json

    if not raw_uv or not isinstance(raw_uv, str) or len(raw_uv) > _MAX_FACE_UV_JSON_BYTES:
        return None
    try:
        payload = json.loads(raw_uv)
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    faces = payload.get("faces")
    if not isinstance(faces, list):
        return None
    clean_faces = []
    any_repaired = False
    for rec in faces:
        if not isinstance(rec, (list, tuple)) or len(rec) < 3:
            clean_faces.append((None, None, 0))
            any_repaired = True
            continue
        raw_front, raw_back, raw_flip = rec[0], rec[1], rec[2]
        front_ok = _valid_face_uv_side(raw_front)
        back_ok = raw_back is None or _valid_face_uv_side(raw_back)
        flip_ok = isinstance(raw_flip, (int, bool)) and raw_flip in (0, 1, False, True)
        if front_ok and back_ok and flip_ok:
            clean_faces.append(rec)
        else:
            clean_faces.append((
                raw_front if front_ok else None,
                raw_back if (raw_back is not None and back_ok) else None,
                1 if (flip_ok and (raw_flip is True or raw_flip == 1)) else 0,
            ))
            any_repaired = True
    if any_repaired:
        out = dict(payload)
        out["faces"] = clean_faces
        return out
    return payload

def _unplaced_shape(fp):
    """Returns ``fp.Shape`` with ``fp.Placement`` stripped into a mutable
    ``Part.Shape`` wrapper sharing the same OCCT ``TopoDS_TShape``, so
    ``ViewProvider``'s ``pcTransform`` applies ``Placement`` once and local UV
    coordinates never swim."""
    shape = getattr(fp, "Shape", None)
    if shape is None or shape.isNull():
        return shape
    pl = getattr(fp, "Placement", None)
    if pl is not None and not pl.isIdentity():
        sh = Part.Shape(shape)
        sh.Placement = App.Placement()
        return sh
    return shape

def _same_local_tshape(s1, s2):
    if s1 is None or s2 is None or s1.isNull() or s2.isNull():
        return False
    try:
        return bool(s1.isPartner(s2)) and s1.Orientation == s2.Orientation
    except Exception:
        return False

def _initial_side_diffuse_rgba(side_entry, mats_dict, doc_uid=None):
    if isinstance(side_entry, (list, tuple)) and side_entry:
        if side_entry[0] == "t" and len(side_entry) >= 2:
            mk = side_entry[1]
            if not isinstance(mk, str) or not mk:
                return _DEFAULT_FACE_RGBA
            mi = mats_dict.get(mk) if isinstance(mats_dict, dict) else None
            if mi is None:
                mi = _PROCESS_MAT_CACHE.get(mk, doc_uid=doc_uid)
            if isinstance(mi, dict):
                rc = _safe_rgba_u8_list(mi.get("rgba"), default=(200, 200, 200, 255))
                op = max(0.0, min(1.0, _safe_float(mi.get("opacity", 1.0), 1.0)))
                return (rc[0] / 255.0, rc[1] / 255.0, rc[2] / 255.0, op)
        elif len(side_entry) >= 5:
            return _safe_rgba_float(side_entry[1:5], default=_DEFAULT_FACE_RGBA)
    return _DEFAULT_FACE_RGBA

_TEXTURE_DOC_OBSERVER = None

class _TextureDocumentObserver:
    """Handles document-level texture lifecycle hooks outside ``execute()`` and
    ``onChanged()``:

    - Resolves pasted textured objects (attaching/creating ``OpenSKPTextures``
      inside a transaction and installing GUI ViewProviders) via
      ``slotCreatedObject`` / ``slotChangedObject`` queued onto
      ``QTimer.singleShot(0, ...)`` in GUI and flushed on
      ``slotRecomputedDocument`` in headless or synchronous callers.
    - Switches ``"Textured"`` ViewProviders to ``"Flat Lines"`` while writing
      an ``.FCStd`` archive (restoring ``"Textured"`` immediately after save,
      even if saving fails, and preserving any non-``"Textured"`` mode chosen
      by the user).
    - Releases per-object and per-document caches when objects or documents
      close (#30)."""

    def __init__(self):
        self._saved_modes = {}  # doc_uid -> (doc_name, [obj_name, ...])
        self._pending_docs = {}  # doc_uid -> {"doc_name": str, "store_updated": bool, "created_names": set[str]}
        self._restoring_docs = set()
        self._flushing_docs = set()
        self._timer_scheduled = False

    def _forget_doc(self, uid):
        if uid is None:
            return
        self._saved_modes.pop(uid, None)
        self._pending_docs.pop(uid, None)
        self._restoring_docs.discard(uid)
        self._flushing_docs.discard(uid)

    def _queue_doc_sync(self, doc, store_updated=False, obj_name=None):
        if doc is None:
            return
        uid = _doc_uid(doc)
        if (
            uid is None
            or uid in _ACTIVE_IMPORT_TEX_CTX_BY_DOC
            or uid in self._flushing_docs
            or uid in self._restoring_docs
        ):
            return
        # Document::importObjects() (used by copyObject and GUI Copy/Paste) sets
        # BOTH Status::Restoring and Status::Importing while firing
        # slotCreatedObject, whereas full .FCStd open sets Status::Restoring with
        # Status::Importing == False. Skip only full-document restores and active
        # undo/redo transactions.
        if getattr(doc, "Transacting", False):
            return
        if getattr(doc, "Restoring", False) and not getattr(doc, "Importing", False):
            return
        doc_name = getattr(doc, "Name", "") or ""
        if not doc_name:
            return
        entry = self._pending_docs.get(uid)
        if entry is None:
            entry = {
                "doc_name": doc_name,
                "store_updated": bool(store_updated),
                "created_names": set(),
            }
            self._pending_docs[uid] = entry
        else:
            entry["doc_name"] = doc_name
            if store_updated:
                entry["store_updated"] = True
        if obj_name:
            entry["created_names"].add(obj_name)
        if store_updated:
            _UNRESOLVED_MISSING_KEYS_BY_DOC.pop(uid, None)
        if App.GuiUp and not self._timer_scheduled:
            try:
                from PySide import QtCore

                self._timer_scheduled = True
                QtCore.QTimer.singleShot(0, self._flush_pending_docs)
            except Exception:
                self._timer_scheduled = False

    def _flush_pending_docs(self):
        self._timer_scheduled = False
        for uid, entry in list(self._pending_docs.items()):
            if uid in self._restoring_docs or uid in self._flushing_docs:
                continue
            doc_name = entry.get("doc_name") or ""
            try:
                doc = App.getDocument(doc_name) if doc_name else None
            except Exception:
                doc = None
            if doc is None or _doc_uid(doc) != uid:
                self._pending_docs.pop(uid, None)
                continue
            if getattr(doc, "Restoring", False) or getattr(doc, "Transacting", False):
                continue
            self._flush_doc(doc)

    def _flush_doc(self, doc, force_store_updated=False):
        if doc is None:
            return
        uid = _doc_uid(doc)
        if (
            uid is None
            or uid in _ACTIVE_IMPORT_TEX_CTX_BY_DOC
            or uid in self._flushing_docs
            or uid in self._restoring_docs
        ):
            return
        if getattr(doc, "Restoring", False) or getattr(doc, "Transacting", False):
            return
        entry = self._pending_docs.pop(uid, None)
        store_updated = bool(force_store_updated or (entry is not None and entry.get("store_updated")))
        created_names = set(entry.get("created_names", ())) if entry is not None else set()
        if store_updated:
            _UNRESOLVED_MISSING_KEYS_BY_DOC.pop(uid, None)

        self._flushing_docs.add(uid)
        try:
            store, linked_objs, store_mutated = _sync_pasted_textures_for_document(doc, use_transaction=True)
            if App.GuiUp:
                from . import view_providers

                linked_names = {getattr(o, "Name", "") for o in linked_objs}
                checked_names = set()
                candidates = list(linked_objs)
                for nm in created_names:
                    try:
                        co = doc.getObject(nm)
                    except Exception:
                        co = None
                    if co is not None:
                        candidates.append(co)
                for obj in candidates:
                    oname = getattr(obj, "Name", "")
                    if not oname or oname in checked_names:
                        continue
                    checked_names.add(oname)
                    proxy = getattr(obj, "Proxy", None)
                    if isinstance(proxy, _TexturedObjectProxy):
                        vobj = getattr(obj, "ViewObject", None)
                        vp = getattr(vobj, "Proxy", None) if vobj is not None else None
                        if not isinstance(vp, view_providers._TexturedViewProviderProxy):
                            view_providers.ensure_textured_view_provider(obj, on_restore=False)
                        else:
                            if oname in linked_names or store_updated or store_mutated:
                                vp._rebuild_if_needed(obj)
                            if getattr(vp, "_restored_mode", None) == "Textured":
                                view_providers.ensure_textured_view_provider(obj, on_restore=True)
                    elif getattr(obj, "IsSketchUpTextureStore", False):
                        view_providers.attach_store_view_provider(obj)
                if store is not None:
                    view_providers.attach_store_view_provider(store)
                if store_updated or store_mutated:
                    stores_to_notify = []
                    if store is not None:
                        stores_to_notify.append(store)
                    else:
                        for obj in getattr(doc, "Objects", ()) or ():
                            if getattr(obj, "IsSketchUpTextureStore", False):
                                stores_to_notify.append(obj)
                    for st in stores_to_notify:
                        view_providers.attach_store_view_provider(st)
                        view_providers.notify_store_view_providers(st)
        finally:
            self._flushing_docs.discard(uid)

    def _restore_doc_modes(self, uid):
        if not App.GuiUp:
            return
        from . import view_providers

        view_providers.restore_doc_modes(self, uid)

    def slotCreatedObject(self, obj, *args):
        if obj is None:
            return
        tid = getattr(obj, "TypeId", "")
        if tid not in ("Part::FeaturePython", "App::FeaturePython"):
            return
        doc = getattr(obj, "Document", None)
        if doc is None:
            return
        self._queue_doc_sync(
            doc,
            store_updated=(tid == "App::FeaturePython"),
            obj_name=getattr(obj, "Name", None),
        )

    def slotChangedObject(self, obj, prop, *args):
        if prop not in ("TexturePack", "MaterialsJSON", "SketchUpFaceUVsJSON"):
            return
        if obj is None:
            return
        doc = getattr(obj, "Document", None)
        if doc is None:
            return
        if prop in ("TexturePack", "MaterialsJSON"):
            if getattr(obj, "IsSketchUpTextureStore", False):
                self._queue_doc_sync(doc, store_updated=True)
        elif prop == "SketchUpFaceUVsJSON":
            if (
                getattr(obj, "TypeId", "") == "Part::FeaturePython"
                and getattr(obj, "SketchUpTextureStore", None) is None
            ):
                self._queue_doc_sync(doc, store_updated=False, obj_name=getattr(obj, "Name", None))

    def slotRecomputedDocument(self, doc, *args):
        if doc is None:
            return
        uid = _doc_uid(doc)
        if uid in self._pending_docs:
            self._flush_doc(doc)

    def slotUndoDocument(self, doc, *args):
        if doc is not None:
            self._pending_docs.pop(_doc_uid(doc), None)

    def slotRedoDocument(self, doc, *args):
        if doc is not None:
            self._pending_docs.pop(_doc_uid(doc), None)

    def slotStartSaveDocument(self, doc, *args):
        if not App.GuiUp or doc is None:
            return
        from . import view_providers

        view_providers.handle_start_save_document(self, doc)

    def slotFinishSaveDocument(self, doc, *args):
        if not App.GuiUp or doc is None:
            return
        self._restore_doc_modes(_doc_uid(doc))

    def slotStartRestoreDocument(self, doc, *args):
        if doc is None:
            return
        uid = _doc_uid(doc)
        if uid is not None:
            self._restoring_docs.add(uid)

    def slotFinishRestoreDocument(self, doc, *args):
        if doc is None:
            return
        uid = _doc_uid(doc)
        self._restoring_docs.discard(uid)
        self._pending_docs.pop(uid, None)
        has_store = False
        if App.GuiUp:
            from . import view_providers

            stores = []
            for obj in getattr(doc, "Objects", ()):
                proxy = getattr(obj, "Proxy", None)
                if isinstance(proxy, _TexturedObjectProxy):
                    proxy._ensure_gui_view_provider(obj, on_restore=True)
                elif getattr(obj, "IsSketchUpTextureStore", False):
                    view_providers.attach_store_view_provider(obj)
                    stores.append(obj)
            has_store = bool(stores)
            for st in stores:
                view_providers.notify_store_view_providers(st)
        else:
            has_store = _find_doc_texture_store_fast(doc) is not None
        if has_store and _UNRESOLVED_PASTE_OBJS_BY_DOC:
            try:
                open_docs = list(App.listDocuments().values())
            except Exception:
                open_docs = []
            for other_doc in open_docs:
                other_uid = _doc_uid(other_doc)
                if other_uid is not None and other_uid != uid and _UNRESOLVED_PASTE_OBJS_BY_DOC.get(other_uid):
                    self._queue_doc_sync(other_doc, store_updated=True)

    def slotDeletedObject(self, obj, *args):
        vp_mod = sys.modules.get("freecad.openskp_importer.view_providers")
        if vp_mod is not None:
            vp_mod.handle_deleted_object(obj)

    def slotDeletedDocument(self, doc, *args):
        if doc is not None:
            self._forget_doc(_doc_uid(doc))
        _clear_doc_texture_caches(doc)

def _ensure_texture_doc_observer():
    global _TEXTURE_DOC_OBSERVER
    if _TEXTURE_DOC_OBSERVER is not None:
        return
    if App is not None and hasattr(App, "addDocumentObserver"):
        try:
            obs = _TextureDocumentObserver()
            App.addDocumentObserver(obs)
            _TEXTURE_DOC_OBSERVER = obs
        except Exception as exc:
            App.Console.PrintLog(f"openskp: could not register texture document observer: {exc}\n")

def _collect_object_needed_mat_keys(fp):
    payload = _parse_face_uvs_payload(getattr(fp, "SketchUpFaceUVsJSON", "") or "")
    if payload is None:
        return None
    mks = set()
    for rec in payload.get("faces", ()):
        for side in (rec[0], rec[1]):
            if side is not None and side[0] == "t" and isinstance(side[1], str) and side[1]:
                mks.add(side[1])
    return mks

def _find_doc_texture_store_fast(doc):
    if doc is None:
        return None
    try:
        cand = doc.getObject("OpenSKPTextures")
        if cand is not None and getattr(cand, "IsSketchUpTextureStore", False):
            return cand
    except Exception as exc:
        App.Console.PrintLog(f"openskp: fast texture store lookup failed: {exc}\n")
    doc_uid = _doc_uid(doc)
    objs = getattr(doc, "Objects", ()) or ()
    neg_ent = _UNRESOLVED_MISSING_KEYS_BY_DOC.get(doc_uid)
    if neg_ent is not None and neg_ent[0] == len(objs) and neg_ent[1] is None:
        return None
    for o in objs:
        if getattr(o, "IsSketchUpTextureStore", False):
            return o
    return None

def _open_stores_token():
    try:
        open_docs = list(App.listDocuments().values())
    except Exception:
        open_docs = []
    parts = []
    for d in open_docs:
        st = _find_doc_texture_store_fast(d)
        if st is not None:
            raw_m = getattr(st, "MaterialsJSON", "") or ""
            parts.append((_doc_uid(d), st.Name, getattr(st, "TexturePack", "") or "", len(raw_m), hash(raw_m)))
    return tuple(parts)

def _sync_pasted_textures_for_document(doc, use_transaction=False):
    """Resolves textured materials and image blobs for unlinked pasted
    ``Part::FeaturePython`` objects in ``doc`` in a single batch pass while
    scanning only newly added objects since the last check under the same open
    store state (avoiding quadratic ``doc.Objects`` rescans on unresolved pastes).

    Returns ``(store_or_None, linked_objs, store_mutated)``. When
    ``use_transaction`` is True and mutations are needed, wraps them in an undo
    transaction (unless one is already open) and clears ``Touched`` flags on the
    store and newly linked objects afterwards."""
    if doc is None:
        return None, [], False
    doc_uid = _doc_uid(doc)
    if doc_uid is not None and doc_uid in _ACTIVE_IMPORT_TEX_CTX_BY_DOC:
        return None, [], False

    all_objs = list(getattr(doc, "Objects", ()) or ())
    objs_len = len(all_objs)
    existing_store = _find_doc_texture_store_fast(doc)
    existing_store_name = existing_store.Name if existing_store is not None else None
    stores_tok = _open_stores_token()
    neg_state = _UNRESOLVED_MISSING_KEYS_BY_DOC.get(doc_uid)
    same_env = (
        neg_state is not None
        and neg_state[1] == existing_store_name
        and neg_state[2] == stores_tok
    )

    if same_env:
        start_idx = min(neg_state[0], objs_len)
        candidates = all_objs[start_idx:]
    else:
        tracked = _UNRESOLVED_PASTE_OBJS_BY_DOC.get(doc_uid)
        if tracked:
            seen_names = set()
            candidates = []
            for nm in list(tracked):
                o_t = doc.getObject(nm)
                if o_t is not None:
                    candidates.append(o_t)
                    seen_names.add(nm)
            for o_a in all_objs:
                if o_a.Name not in seen_names and getattr(o_a, "SketchUpTextureStore", None) is None:
                    candidates.append(o_a)
        else:
            candidates = all_objs

    pending = []
    all_needed_mks = set()
    tracked_set = _UNRESOLVED_PASTE_OBJS_BY_DOC.setdefault(doc_uid, set()) if doc_uid is not None else None
    for obj in candidates:
        if obj is None or getattr(obj, "TypeId", "") != "Part::FeaturePython":
            continue
        if getattr(obj, "SketchUpTextureStore", None) is not None:
            if tracked_set is not None:
                tracked_set.discard(obj.Name)
            continue
        if "SketchUpFaceUVsJSON" not in getattr(obj, "PropertiesList", ()):
            continue
        mks = _collect_object_needed_mat_keys(obj)
        if mks:
            pending.append((obj, mks))
            all_needed_mks.update(mks)

    if not pending:
        if same_env and doc_uid is not None:
            _UNRESOLVED_MISSING_KEYS_BY_DOC[doc_uid] = (objs_len, existing_store_name, stores_tok, neg_state[3])
        return existing_store, [], False

    if (
        same_env
        and all_needed_mks.issubset(neg_state[3])
        and all(_PROCESS_MAT_CACHE.get(mk, doc_uid=doc_uid) is None for mk in all_needed_mks)
    ):
        _UNRESOLVED_MISSING_KEYS_BY_DOC[doc_uid] = (objs_len, existing_store_name, stores_tok, neg_state[3])
        if tracked_set is not None:
            for obj, _ in pending:
                tracked_set.add(obj.Name)
        return existing_store, [], False

    if existing_store is not None:
        have_mats, have_blobs = _read_store_pack(existing_store)
    else:
        have_mats, have_blobs = {}, {}

    resolved_mats = {}
    resolved_blobs = {}
    missing_mks = set()
    missing_tids = set()

    for mk in all_needed_mks:
        mv = have_mats.get(mk)
        if not isinstance(mv, dict):
            mv = _PROCESS_MAT_CACHE.get(mk, doc_uid=doc_uid)
        if isinstance(mv, dict):
            resolved_mats[mk] = mv
            tid = mv.get("tex_id")
            if isinstance(tid, str) and tid:
                if tid not in have_blobs:
                    blob = _PROCESS_TEX_CACHE.get(tid, doc_uid=doc_uid)
                    if blob is not None:
                        resolved_blobs[tid] = blob
                    else:
                        missing_tids.add(tid)
        else:
            missing_mks.add(mk)

    if missing_mks or missing_tids:
        try:
            open_docs = list(App.listDocuments().values())
        except Exception:
            open_docs = []
        for other_doc in open_docs:
            if other_doc is doc:
                continue
            o = _find_doc_texture_store_fast(other_doc)
            if o is None:
                continue
            o_mats, o_blobs = _read_store_pack(o)
            for mk in list(missing_mks):
                mv = o_mats.get(mk)
                if isinstance(mv, dict):
                    resolved_mats[mk] = mv
                    missing_mks.discard(mk)
                    tid = mv.get("tex_id")
                    if isinstance(tid, str) and tid and tid not in have_blobs and tid not in resolved_blobs:
                        missing_tids.add(tid)
            for tid in list(missing_tids):
                blob = o_blobs.get(tid) if o_blobs is not None else None
                if blob is not None:
                    resolved_blobs[tid] = blob
                    missing_tids.discard(tid)
            if not missing_mks and not missing_tids:
                break

    valid_mats = {}
    valid_blobs = {}
    still_missing_mks = set(missing_mks)
    for mk, mv in resolved_mats.items():
        tid = mv.get("tex_id")
        if isinstance(tid, str) and tid:
            if tid in have_blobs:
                valid_mats[mk] = mv
            elif tid in resolved_blobs:
                valid_mats[mk] = mv
                valid_blobs[tid] = resolved_blobs[tid]
            else:
                still_missing_mks.add(mk)
        else:
            still_missing_mks.add(mk)

    if not valid_mats and existing_store is None:
        if doc_uid is not None:
            for obj, _ in pending:
                tracked_set.add(obj.Name)
            prev_miss = neg_state[3] if same_env else set()
            _UNRESOLVED_MISSING_KEYS_BY_DOC[doc_uid] = (
                objs_len,
                None,
                stores_tok,
                prev_miss | still_missing_mks,
            )
        return None, [], False

    need_store_write = (
        existing_store is None
        or not getattr(existing_store, "TexturePack", "")
        or any(mk not in have_mats for mk in valid_mats)
        or any(tid not in have_blobs for tid in valid_blobs)
    )
    has_completable = False
    for _obj, mks in pending:
        complete = True
        for mk in mks:
            mv = valid_mats.get(mk)
            if not isinstance(mv, dict):
                mv = have_mats.get(mk)
            tid = mv.get("tex_id") if isinstance(mv, dict) else None
            if not (isinstance(tid, str) and tid and (tid in have_blobs or tid in valid_blobs)):
                complete = False
                break
        if complete:
            has_completable = True
            break

    if not need_store_write and not has_completable:
        if doc_uid is not None:
            for obj, _ in pending:
                tracked_set.add(obj.Name)
            prev_miss = neg_state[3] if same_env else set()
            _UNRESOLVED_MISSING_KEYS_BY_DOC[doc_uid] = (
                objs_len,
                existing_store_name,
                stores_tok,
                prev_miss | still_missing_mks,
            )
        return existing_store, [], False

    opened_tx = False
    if use_transaction and getattr(doc, "UndoMode", 0) and not _has_active_transaction(doc):
        try:
            doc.openTransaction(translate("OpenSKP", "Attach SketchUp textures"))
            opened_tx = True
        except Exception:
            opened_tx = False

    linked_objs = []
    store = existing_store
    try:
        if need_store_write:
            store = _ensure_document_texture_store(doc, valid_blobs, valid_mats)
        final_mats, final_blobs = _read_store_pack(store)
        for obj, mks in pending:
            complete = True
            for mk in mks:
                mv = final_mats.get(mk)
                tid = mv.get("tex_id") if isinstance(mv, dict) else None
                if not (isinstance(tid, str) and tid and tid in final_blobs):
                    complete = False
                    break
            if complete:
                obj.SketchUpTextureStore = store
                linked_objs.append(obj)
                if tracked_set is not None:
                    tracked_set.discard(obj.Name)
            elif tracked_set is not None:
                tracked_set.add(obj.Name)
        if opened_tx:
            doc.commitTransaction()
            opened_tx = False
    except Exception:
        if opened_tx:
            try:
                doc.abortTransaction()
            except Exception as abort_exc:
                App.Console.PrintLog(f"openskp: could not abort paste texture transaction: {abort_exc}\n")
        raise

    if need_store_write and store is not None:
        _purge_touched(store)
    for obj in linked_objs:
        _purge_touched(obj)

    if doc_uid is not None:
        new_len = len(getattr(doc, "Objects", ()) or ())
        new_tok = _open_stores_token()
        prev_miss = neg_state[3] if same_env else set()
        _UNRESOLVED_MISSING_KEYS_BY_DOC[doc_uid] = (
            new_len,
            store.Name,
            new_tok,
            (prev_miss | still_missing_mks) if still_missing_mks else set(),
        )
    return store, linked_objs, need_store_write


class _TexturedObjectProxy:
    """Part::FeaturePython proxy preserving exact B-rep ``Shape`` across
    recompute, copy/paste, undo/redo, and ``.FCStd`` save/reopen (#30)."""

    def __init__(self, fp=None):
        _ensure_texture_doc_observer()

    def execute(self, fp):
        """No-op: ``Shape`` is stored, not computed.

        Paste resolution and ViewProvider setup happen in
        :class:`_TextureDocumentObserver` and :meth:`onDocumentRestored`,
        never inside ``execute()``."""
        return None

    def onDocumentRestored(self, fp):
        _ensure_texture_doc_observer()
        try:
            fp.setEditorMode("SketchUpFaceUVsJSON", 2)
        except Exception as exc:
            App.Console.PrintLog(f"openskp: could not hide SketchUpFaceUVsJSON on restore: {exc}\n")
        if App.GuiUp:
            self._ensure_gui_view_provider(fp, on_restore=True)

    def _ensure_gui_view_provider(self, fp, on_restore=False):
        if not App.GuiUp:
            return
        from . import view_providers

        view_providers.ensure_textured_view_provider(fp, on_restore=on_restore)

    def dumps(self):
        return {}

    def loads(self, state):
        _ensure_texture_doc_observer()
        return None

def _has_any_textured_face(face_uvs):
    if not face_uvs:
        return False
    for rec in face_uvs:
        if rec[0][0] == "t":
            return True
        if rec[1] is not None and rec[1][0] == "t":
            return True
    return False

def _create_geometry_object(
    doc,
    base_name,
    label,
    shape,
    colors,
    stats,
    face_uvs=None,
    soft_midpoints=None,
    face_materials=None,
    face_tags=None,
):
    """Creates a plain ``Part::Feature`` unless ``textures=True`` and at least
    one face on ``shape`` uses a valid textured material, in which case only
    this object becomes ``Part::FeaturePython`` (#30)."""
    import json

    tex_ctx = stats.get("_tex_ctx")
    if tex_ctx is not None and face_uvs is not None and len(face_uvs) == shape.countElement("Face") and _has_any_textured_face(face_uvs):
        needed_mats = {}
        needed_blobs = {}
        for rec in face_uvs:
            for side in (rec[0], rec[1]):
                if side is not None and side[0] == "t":
                    mk = side[1]
                    mv = tex_ctx["mat_entries"].get(mk)
                    if mv is not None:
                        needed_mats[mk] = mv
                        tid = mv["tex_id"]
                        needed_blobs[tid] = tex_ctx["tex_blobs"][tid]
        store = _acquire_import_texture_store(doc, tex_ctx, needed_blobs, needed_mats)
        obj = doc.addObject("Part::FeaturePython", base_name)
        obj.Label = label
        obj.Shape = shape
        obj.addProperty(
            "App::PropertyLinkHidden",
            "SketchUpTextureStore",
            "SketchUp",
            "Document-wide SketchUp texture store",
        )
        obj.SketchUpTextureStore = store
        obj.addProperty(
            "App::PropertyString",
            "SketchUpFaceUVsJSON",
            "SketchUp",
            "Per-face SketchUp texture and UV mapping",
        )
        try:
            obj.setEditorMode("SketchUpFaceUVsJSON", 2)
        except Exception as exc:
            App.Console.PrintLog(f"openskp: could not hide SketchUpFaceUVsJSON property: {exc}\n")
        compact = {"v": 1, "faces": [[r[0], r[1], r[2]] for r in face_uvs]}
        if soft_midpoints:
            compact["soft"] = [
                [round(p[0], 1), round(p[1], 1), round(p[2], 1)] for p in soft_midpoints[:8000]
            ]
        obj.SketchUpFaceUVsJSON = json.dumps(compact, separators=(",", ":"))
        _set_face_metadata_properties(obj, colors, face_materials, face_tags)
        obj.Proxy = _TexturedObjectProxy(obj)
        stats["textured_objects"] = stats.get("textured_objects", 0) + 1
        if App.GuiUp:
            from . import view_providers

            view_providers.attach_textured_view_provider(obj, colors)
        return obj

    obj = doc.addObject("Part::Feature", base_name)
    obj.Label = label
    obj.Shape = shape
    _set_face_metadata_properties(obj, colors, face_materials, face_tags)
    if App.GuiUp and hasattr(obj, "ViewObject") and obj.ViewObject is not None:
        if len(colors) == shape.countElement("Face"):
            obj.ViewObject.DiffuseColor = colors
    return obj


_ensure_texture_doc_observer()
