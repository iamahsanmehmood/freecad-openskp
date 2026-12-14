"""GUI / Coin3D ViewProviders for textured SketchUp objects.

This module holds all Coin3D (``pivy.coin``) rendering code and FreeCAD
ViewProvider proxies. It is imported lazily only when ``App.GuiUp`` is true
(or when restoring GUI ViewProviders from a saved ``.FCStd``) so console and
headless ``freecadcmd`` sessions never touch Coin or GUI dependencies.
"""
from __future__ import annotations

import math

import FreeCAD as App
import Part

from .textures import (
    INCH_TO_MM,
    _DEFAULT_FACE_RGBA,
    _PROCESS_MAT_CACHE,
    _PROCESS_TEX_CACHE,
    _UNRESOLVED_PASTE_OBJS_BY_DOC,
    _apply_m12,
    _brep_face_normal_tuple,
    _decode_gl_texture_tuple,
    _doc_uid,
    _ensure_texture_doc_observer,
    _initial_side_diffuse_rgba,
    _is_straight_edge,
    _material_key,
    _parse_face_uvs_payload,
    _resolve_object_materials_and_blobs,
    _rgb_key,
    _safe_float,
    _safe_rgba_float,
    _safe_rgba_u8_list,
    _same_local_tshape,
    _unplaced_shape,
)

class _LiveCoinTextureRegistry:
    """Refcounted registry of live ``SoTexture2`` nodes keyed by
    ``(doc_uid, store_name, mat_key)``. Keeps each ``SoTexture2`` node shared for
    as long as at least one ``_TexturedViewProviderProxy`` holds it in its scene
    graph (even above 256 MB of decoded textures), and releases it as soon as no
    object uses it or its document closes."""

    def __init__(self):
        self._entries = {}  # key -> [value, nbytes, refcount]
        self.total_bytes = 0

    def __len__(self):
        return len(self._entries)

    def __contains__(self, key):
        return key in self._entries

    def clear(self):
        self._entries.clear()
        self.total_bytes = 0

    def peek(self, key):
        ent = self._entries.get(key)
        return ent[0] if ent is not None else None

    def acquire(self, key, build_fn):
        ent = self._entries.get(key)
        if ent is not None:
            ent[2] += 1
            return ent[0]
        built = build_fn()
        if built is None:
            return None
        val, nbytes = built
        nb = max(1, int(nbytes))
        self._entries[key] = [val, nb, 1]
        self.total_bytes += nb
        return val

    def release(self, key):
        ent = self._entries.get(key)
        if ent is None:
            return
        ent[2] -= 1
        if ent[2] <= 0:
            self._entries.pop(key, None)
            self.total_bytes = max(0, self.total_bytes - ent[1])

    def release_doc(self, doc_uid):
        if doc_uid is None:
            return
        dead = [k for k in self._entries if isinstance(k, tuple) and k and k[0] == doc_uid]
        for k in dead:
            _, nb, _ = self._entries.pop(k)
            self.total_bytes = max(0, self.total_bytes - nb)

_LIVE_COIN_TEX_NODES = _LiveCoinTextureRegistry()

_COIN_TEX_NODE_CACHE = _LIVE_COIN_TEX_NODES

class _TextureStoreViewProviderProxy:
    def __init__(self, vobj=None):
        if vobj is not None:
            vobj.Proxy = self

    def attach(self, vobj):
        self.vobj = vobj

    def getDisplayModes(self, vobj):
        return ["Standard"]

    def getDefaultDisplayMode(self):
        return "Standard"

    def setDisplayMode(self, mode):
        return mode

    def dumps(self):
        return {}

    def loads(self, state):
        return None

class _TexturedViewProviderProxy:
    """Python ViewProvider building Coin3D's ``"Textured"`` display mode from
    unplaced ``fp.Shape`` and ``openskp``'s ``face_uv_basis`` + ``compute_face_uv``,
    sharing ``SoTexture2`` nodes per material and store and mapping picked Coin
    primitives back to ``Face{i}`` / ``Edge{j}`` (#30)."""

    def __init__(self, vobj=None):
        _ensure_texture_doc_observer()
        self._user_display_mode = "Textured"
        self._restored_mode = None
        self._switching_for_save = False
        self._rebuild_count = 0
        self._last_unplaced_shape = None
        self._last_raw_uv = None
        self._last_appearance_sig = None
        self._last_store_sig = None
        self._had_unresolved_textures = False
        self._face_pick_map = {}
        self._edge_pick_map = []
        self._held_tex_keys = set()
        if vobj is not None:
            vobj.Proxy = self

    def _ensure_attrs(self):
        if not hasattr(self, "_user_display_mode"):
            self._user_display_mode = "Textured"
        if not hasattr(self, "_restored_mode"):
            self._restored_mode = None
        if not hasattr(self, "_switching_for_save"):
            self._switching_for_save = False
        if not hasattr(self, "_rebuild_count"):
            self._rebuild_count = 0
        if not hasattr(self, "_last_unplaced_shape"):
            self._last_unplaced_shape = None
        if not hasattr(self, "_last_raw_uv"):
            self._last_raw_uv = None
        if not hasattr(self, "_last_appearance_sig"):
            self._last_appearance_sig = None
        if not hasattr(self, "_last_store_sig"):
            self._last_store_sig = None
        if not hasattr(self, "_had_unresolved_textures"):
            self._had_unresolved_textures = False
        if not hasattr(self, "_face_pick_map"):
            self._face_pick_map = {}
        if not hasattr(self, "_edge_pick_map"):
            self._edge_pick_map = []
        if not hasattr(self, "_held_tex_keys"):
            self._held_tex_keys = set()

    def _replace_held_tex_keys(self, new_keys):
        self._ensure_attrs()
        for dead_key in self._held_tex_keys - new_keys:
            _LIVE_COIN_TEX_NODES.release(dead_key)
        self._held_tex_keys = set(new_keys)

    def onDelete(self, vobj, subelements):
        self._replace_held_tex_keys(set())
        return True

    def attach(self, vobj):
        from pivy import coin

        _ensure_texture_doc_observer()
        self._ensure_attrs()
        self.vobj = vobj
        self.tex_root = coin.SoSeparator()
        self.tex_root.setName("OpenSKPTexturedRoot")
        vobj.addDisplayMode(self.tex_root, "Textured")
        self._rebuild_if_needed(vobj.Object)

    def getDisplayModes(self, vobj):
        return ["Textured"]

    def getDefaultDisplayMode(self):
        return "Textured"

    def setDisplayMode(self, mode):
        return mode

    def getElementPicked(self, pp):
        self._ensure_attrs()
        vobj = getattr(self, "vobj", None)
        if vobj is not None and getattr(vobj, "DisplayMode", "Textured") != "Textured":
            raise NotImplementedError
        if pp is None:
            raise NotImplementedError
        picked = None
        try:
            from pivy import coin

            path = pp.getPath()
            det = pp.getDetail()
            tail = path.getTail() if (path is not None and det is not None) else None
            if tail is not None:
                sb_n = tail.getName()
                tname = sb_n.getString() if hasattr(sb_n, "getString") else str(sb_n)
                if tname in self._face_pick_map:
                    fmap = self._face_pick_map[tname]
                    fdet = coin.cast(det, "SoFaceDetail") if hasattr(coin, "cast") else det
                    tri_idx = int(fdet.getFaceIndex())
                    if 0 <= tri_idx < len(fmap):
                        picked = f"Face{fmap[tri_idx]}"
                elif tname == "OpenSKPEdgeBatch":
                    ldet = coin.cast(det, "SoLineDetail") if hasattr(coin, "cast") else det
                    line_idx = int(ldet.getLineIndex())
                    if 0 <= line_idx < len(self._edge_pick_map):
                        picked = f"Edge{self._edge_pick_map[line_idx]}"
        except Exception:
            picked = None
        if picked is not None:
            return picked
        raise NotImplementedError

    def _appearance_signature(self, vobj):
        if vobj is None:
            return None
        try:
            dc = tuple(_material_key(c) for c in (getattr(vobj, "DiffuseColor", ()) or ()))
        except Exception:
            dc = ()
        try:
            lc_raw = getattr(vobj, "LineColor", None)
            lc = (round(float(lc_raw[0]), 3), round(float(lc_raw[1]), 3), round(float(lc_raw[2]), 3)) if lc_raw else None
        except Exception:
            lc = None
        try:
            lw = round(float(getattr(vobj, "LineWidth", 1.0) or 1.0), 2)
        except Exception:
            lw = 1.0
        try:
            tr = int(getattr(vobj, "Transparency", 0) or 0)
        except Exception:
            tr = 0
        return (dc, lc, lw, tr)

    @staticmethod
    def _store_signature(fp):
        store_obj = getattr(fp, "SketchUpTextureStore", None) if fp is not None else None
        if store_obj is None:
            return None
        raw_m = getattr(store_obj, "MaterialsJSON", "") or ""
        return (
            getattr(store_obj, "Name", None),
            getattr(store_obj, "TexturePack", "") or "",
            len(raw_m),
            hash(raw_m),
        )

    def _rebuild_if_needed(self, fp, force=False):
        self._ensure_attrs()
        if not hasattr(self, "tex_root") or self.tex_root is None or fp is None:
            return
        unplaced = _unplaced_shape(fp)
        raw_uv = getattr(fp, "SketchUpFaceUVsJSON", "") or ""
        vobj = getattr(self, "vobj", None)
        app_sig = self._appearance_signature(vobj)
        store_obj = getattr(fp, "SketchUpTextureStore", None)
        store_name = getattr(store_obj, "Name", None) if store_obj is not None else None
        if (
            not force
            and not self._had_unresolved_textures
            and _same_local_tshape(unplaced, self._last_unplaced_shape)
            and raw_uv == self._last_raw_uv
            and app_sig == self._last_appearance_sig
            and store_name == self._last_store_sig
        ):
            return
        self._rebuild(fp, unplaced_shape=unplaced, raw_uv=raw_uv, app_sig=app_sig, store_sig=store_name)

    def updateData(self, fp, prop):
        if prop in ("Shape", "SketchUpFaceUVsJSON", "SketchUpTextureStore"):
            self._rebuild_if_needed(fp)

    def onChanged(self, vobj, prop):
        self._ensure_attrs()
        if prop == "DisplayMode":
            if not self._switching_for_save:
                try:
                    self._user_display_mode = str(vobj.DisplayMode)
                except Exception as exc:
                    App.Console.PrintLog(f"openskp: could not read DisplayMode in onChanged: {exc}\n")
        elif prop in ("DiffuseColor", "ShapeAppearance", "ShapeColor", "LineColor", "LineWidth", "Transparency"):
            fp = getattr(vobj, "Object", None)
            if fp is not None:
                self._rebuild_if_needed(fp)

    def dumps(self):
        self._ensure_attrs()
        return {"mode": self._user_display_mode}

    def loads(self, state):
        _ensure_texture_doc_observer()
        self._ensure_attrs()
        if isinstance(state, dict) and isinstance(state.get("mode"), str):
            self._restored_mode = state["mode"]
            self._user_display_mode = state["mode"]
        return None

    def _acquire_coin_texture_node(self, doc_uid, store_name, mat_key, mat_info, blobs_map, new_held_keys):
        from pivy import coin

        if not isinstance(mat_key, str) or not mat_key or not isinstance(mat_info, dict):
            return None
        cache_key = (doc_uid, store_name, mat_key)
        if cache_key in new_held_keys:
            hit = _LIVE_COIN_TEX_NODES.peek(cache_key)
            if hit is not None:
                return hit
        if cache_key in self._held_tex_keys:
            hit = _LIVE_COIN_TEX_NODES.peek(cache_key)
            if hit is not None:
                new_held_keys.add(cache_key)
                return hit

        def _build_node():
            tid = mat_info.get("tex_id")
            if not isinstance(tid, str) or not tid:
                return None
            raw_bytes = blobs_map.get(tid) if blobs_map is not None else None
            if raw_bytes is None:
                raw_bytes = _PROCESS_TEX_CACHE.get(tid, doc_uid=doc_uid)
            if not raw_bytes:
                return None
            decoded = _decode_gl_texture_tuple(tid, raw_bytes, mat_info, doc_uid=doc_uid)
            if decoded is None:
                return None
            w, h, nc, gl_bytes = decoded
            tex = coin.SoTexture2()
            tex.image.setValue(coin.SbVec2s(w, h), nc, gl_bytes)
            tex.model = coin.SoTexture2.MODULATE
            op_m = max(0.0, min(1.0, _safe_float(mat_info.get("opacity", 1.0), 1.0)))
            return (tex, nc == 4 or op_m < 1.0 - 1e-6), max(1, w * h * nc)

        res = _LIVE_COIN_TEX_NODES.acquire(cache_key, _build_node)
        if res is not None:
            new_held_keys.add(cache_key)
        return res

    def _rebuild(self, fp, unplaced_shape=None, raw_uv=None, app_sig=None, store_sig=None):
        from pivy import coin
        from openskp._face_groups import compute_face_uv, face_uv_basis

        self._ensure_attrs()
        if not hasattr(self, "tex_root") or self.tex_root is None or fp is None:
            return
        new_held_keys = set()
        try:
            self.tex_root.removeAllChildren()
            self._face_pick_map = {}
            self._edge_pick_map = []
            shape = unplaced_shape if unplaced_shape is not None else _unplaced_shape(fp)
            if raw_uv is None:
                raw_uv = getattr(fp, "SketchUpFaceUVsJSON", "") or ""
            vobj = getattr(self, "vobj", None)
            if app_sig is None:
                app_sig = self._appearance_signature(vobj)
            if store_sig is None:
                s_o = getattr(fp, "SketchUpTextureStore", None)
                store_sig = getattr(s_o, "Name", None) if s_o is not None else None

            self._last_unplaced_shape = shape if (shape is not None and not shape.isNull()) else None
            self._last_raw_uv = raw_uv
            self._last_appearance_sig = app_sig
            self._last_store_sig = store_sig
            self._had_unresolved_textures = False
            self._rebuild_count += 1

            if shape is None or shape.isNull():
                return
            brep_faces = shape.Faces
            payload = _parse_face_uvs_payload(raw_uv) if raw_uv else None
            if payload is not None:
                face_records = payload.get("faces") or ()
                if len(face_records) != len(brep_faces):
                    face_records = [(None, None, 0)] * len(brep_faces)
            else:
                payload = {}
                face_records = [(None, None, 0)] * len(brep_faces)

            doc_uid = _doc_uid(getattr(fp, "Document", None))
            store_obj = getattr(fp, "SketchUpTextureStore", None)
            if store_obj is None and doc_uid is not None and raw_uv:
                _UNRESOLVED_PASTE_OBJS_BY_DOC.setdefault(doc_uid, set()).add(fp.Name)
            store_name = getattr(store_obj, "Name", "") or "_mem"
            mats_dict, blobs_map = _resolve_object_materials_and_blobs(fp)

            cur_dc = ()
            line_rgb = (0.12, 0.12, 0.12)
            line_w = 0.0
            vobj_transp_alpha = 1.0
            if vobj is not None:
                try:
                    cur_dc = tuple(getattr(vobj, "DiffuseColor", ()) or ())
                except Exception:
                    cur_dc = ()
                try:
                    lc_v = getattr(vobj, "LineColor", None)
                    if lc_v is not None and len(lc_v) >= 3:
                        line_rgb = (
                            _safe_float(lc_v[0], 0.12),
                            _safe_float(lc_v[1], 0.12),
                            _safe_float(lc_v[2], 0.12),
                        )
                except Exception as exc:
                    App.Console.PrintLog(f"openskp: could not read ViewObject.LineColor: {exc}\n")
                try:
                    line_w = _safe_float(getattr(vobj, "LineWidth", 0.0) or 0.0, 0.0)
                except Exception:
                    line_w = 0.0
                try:
                    tr_pct = int(getattr(vobj, "Transparency", 0) or 0)
                    vobj_transp_alpha = max(0.0, min(1.0, 1.0 - tr_pct / 100.0))
                except Exception:
                    vobj_transp_alpha = 1.0

            tex_batches = {}
            solid_batches = {}
            basis_cache = {}
            unresolved = [False]

            def _get_basis(bn_tuple):
                b_hit = basis_cache.get(bn_tuple)
                if b_hit is None:
                    b_hit = face_uv_basis(bn_tuple)
                    basis_cache[bn_tuple] = b_hit
                return b_hit

            def _emit_solid(double_sided, rgba, verts_mm, tris_oriented, verts_nrms, face_1based, alpha_override=None):
                c_rgba = _safe_rgba_float(rgba)
                sb = solid_batches.setdefault(
                    double_sided,
                    {"pts": [], "nrms": [], "idx": [], "colors": [], "transp": [], "any_translucent": False, "faces": []},
                )
                base = len(sb["pts"])
                sb["pts"].extend((v.x, v.y, v.z) for v in verts_mm)
                sb["nrms"].extend(verts_nrms)
                rgb = (c_rgba[0], c_rgba[1], c_rgba[2])
                eff_alpha = max(0.0, min(1.0, c_rgba[3] if alpha_override is None else float(alpha_override)))
                tr = 1.0 - eff_alpha
                if tr > 1e-6:
                    sb["any_translucent"] = True
                for i0, i1, i2 in tris_oriented:
                    sb["colors"].append(rgb)
                    sb["transp"].append(tr)
                    sb["idx"].extend((base + i0, base + i1, base + i2, -1))
                    sb["faces"].append(face_1based)

            def _emit_side(
                side_entry,
                double_sided,
                verts_mm,
                tris_oriented,
                verts_nrms,
                face_1based,
                dc_override=None,
                alpha_override=None,
            ):
                if dc_override is not None:
                    _emit_solid(double_sided, dc_override, verts_mm, tris_oriented, verts_nrms, face_1based)
                    return
                if side_entry[0] == "t" and len(side_entry) >= 5 and isinstance(side_entry[1], str):
                    mk = side_entry[1]
                    minfo = mats_dict.get(mk) if isinstance(mats_dict, dict) else None
                    if minfo is None:
                        minfo = _PROCESS_MAT_CACHE.get(mk, doc_uid=doc_uid)
                    tex_pair = (
                        self._acquire_coin_texture_node(doc_uid, store_name, mk, minfo, blobs_map, new_held_keys)
                        if isinstance(minfo, dict)
                        else None
                    )
                    if tex_pair is not None:
                        tex_node, is_trans = tex_pair
                        base_op = _safe_float(minfo.get("opacity", 1.0), 1.0)
                        eff_op = max(0.0, min(1.0, base_op if alpha_override is None else float(alpha_override)))
                        bkey = (mk, double_sided, round(eff_op, 4))
                        tb = tex_batches.get(bkey)
                        if tb is None:
                            tb = {
                                "pts": [],
                                "nrms": [],
                                "uvs": [],
                                "idx": [],
                                "translucent": is_trans or eff_op < 1.0 - 1e-6,
                                "eff_opacity": eff_op,
                                "tex_node": tex_node,
                                "faces": [],
                            }
                            tex_batches[bkey] = tb
                        tw = _safe_float(minfo.get("tile_w"), 1.0)
                        th = _safe_float(minfo.get("tile_h"), 1.0)
                        if tw <= 1e-12:
                            tw = 1.0
                        if th <= 1e-12:
                            th = 1.0
                        basis_raw = side_entry[2]
                        uv_xf = tuple(side_entry[3]) if isinstance(side_entry[3], (list, tuple)) else None
                        inv_m12 = side_entry[4] if isinstance(side_entry[4], (list, tuple)) else None
                        if isinstance(basis_raw, (list, tuple)) and len(basis_raw) == 3:
                            xr, yr = _get_basis(
                                (
                                    _safe_float(basis_raw[0], 0.0),
                                    _safe_float(basis_raw[1], 0.0),
                                    _safe_float(basis_raw[2], 1.0),
                                )
                            )
                            base = len(tb["pts"])
                            for v, vn_i in zip(verts_mm, verts_nrms, strict=True):
                                tb["pts"].append((v.x, v.y, v.z))
                                tb["nrms"].append(vn_i)
                                p_in = _apply_m12(inv_m12, (v.x / INCH_TO_MM, v.y / INCH_TO_MM, v.z / INCH_TO_MM))
                                tb["uvs"].append(compute_face_uv(p_in, xr, yr, uv_xf, tw, th))
                            for i0, i1, i2 in tris_oriented:
                                tb["idx"].extend((base + i0, base + i1, base + i2, -1))
                                tb["faces"].append(face_1based)
                        else:
                            for i0, i1, i2 in tris_oriented:
                                va, vb, vc = verts_mm[i0], verts_mm[i1], verts_mm[i2]
                                pa = _apply_m12(inv_m12, (va.x / INCH_TO_MM, va.y / INCH_TO_MM, va.z / INCH_TO_MM))
                                pb = _apply_m12(inv_m12, (vb.x / INCH_TO_MM, vb.y / INCH_TO_MM, vb.z / INCH_TO_MM))
                                pc = _apply_m12(inv_m12, (vc.x / INCH_TO_MM, vc.y / INCH_TO_MM, vc.z / INCH_TO_MM))
                                ex, ey, ez = pb[0] - pa[0], pb[1] - pa[1], pb[2] - pa[2]
                                fx, fy, fz = pc[0] - pa[0], pc[1] - pa[1], pc[2] - pa[2]
                                tnx = ey * fz - ez * fy
                                tny = ez * fx - ex * fz
                                tnz = ex * fy - ey * fx
                                tlen = math.sqrt(tnx * tnx + tny * tny + tnz * tnz)
                                tn = (tnx / tlen, tny / tlen, tnz / tlen) if tlen > 1e-12 else (0.0, 0.0, 1.0)
                                xr, yr = face_uv_basis(tn)
                                base = len(tb["pts"])
                                for v_mm, p_loc, vn_i in (
                                    (va, pa, verts_nrms[i0]),
                                    (vb, pb, verts_nrms[i1]),
                                    (vc, pc, verts_nrms[i2]),
                                ):
                                    tb["pts"].append((v_mm.x, v_mm.y, v_mm.z))
                                    tb["nrms"].append(vn_i)
                                    tb["uvs"].append(compute_face_uv(p_loc, xr, yr, uv_xf, tw, th))
                                tb["idx"].extend((base, base + 1, base + 2, -1))
                                tb["faces"].append(face_1based)
                        return
                    unresolved[0] = True
                    if isinstance(minfo, dict):
                        rc = _safe_rgba_u8_list(minfo.get("rgba"), default=(200, 200, 200, 255))
                        op = max(0.0, min(1.0, _safe_float(minfo.get("opacity", 1.0), 1.0)))
                        _emit_solid(
                            double_sided,
                            (rc[0] / 255.0, rc[1] / 255.0, rc[2] / 255.0, op),
                            verts_mm,
                            tris_oriented,
                            verts_nrms,
                            face_1based,
                            alpha_override=alpha_override,
                        )
                        return
                rgba = _safe_rgba_float(side_entry[1:5]) if len(side_entry) >= 5 else _DEFAULT_FACE_RGBA
                _emit_solid(
                    double_sided, rgba, verts_mm, tris_oriented, verts_nrms, face_1based, alpha_override=alpha_override
                )

            has_dc_list = len(cur_dc) == len(brep_faces)
            has_single_dc = len(cur_dc) == 1 and len(brep_faces) >= 1

            for f_idx0, (bf, rec) in enumerate(zip(brep_faces, face_records, strict=True)):
                face_1based = f_idx0 + 1
                front_e, back_e = rec[0], rec[1]
                flipped = 1 if (rec[2] is True or rec[2] == 1) else 0
                try:
                    diag = max(1.0, bf.BoundBox.DiagonalLength)
                    tol = max(0.05, 0.004 * diag)
                    verts_mm, raw_tris = bf.tessellate(tol)
                except Exception as exc:
                    App.Console.PrintLog(f"openskp: failed to tessellate face {face_1based} for textured display: {exc}\n")
                    continue
                if not verts_mm or not raw_tris:
                    continue

                dc_override = None
                front_alpha_override = None
                back_alpha_override = None
                if front_e is None:
                    raw_dc = cur_dc[f_idx0] if f_idx0 < len(cur_dc) else (cur_dc[0] if cur_dc else _DEFAULT_FACE_RGBA)
                    fb_c = _safe_rgba_float(raw_dc)
                    if fb_c[3] >= 0.999 and vobj_transp_alpha < 0.999:
                        fb_c = (fb_c[0], fb_c[1], fb_c[2], vobj_transp_alpha)
                    front_e = ("s", fb_c[0], fb_c[1], fb_c[2], fb_c[3], None)
                elif has_dc_list or has_single_dc:
                    cand_c = _safe_rgba_float(cur_dc[f_idx0] if has_dc_list else cur_dc[0])
                    mk_known = True
                    if front_e[0] == "t" and len(front_e) >= 2 and isinstance(front_e[1], str):
                        fk = front_e[1]
                        f_mi = mats_dict.get(fk) if isinstance(mats_dict, dict) else None
                        if f_mi is None:
                            f_mi = _PROCESS_MAT_CACHE.get(fk, doc_uid=doc_uid)
                        mk_known = isinstance(f_mi, dict)
                    if not mk_known:
                        # Material descriptor is not resolved yet (e.g. unlinked paste before store arrives):
                        # keep _had_unresolved_textures=True so linking/updating the store rebuilds into textured mode,
                        # while drawing the face's DiffuseColor in the meantime.
                        unresolved[0] = True
                        dc_override = cand_c
                    else:
                        init_c = _initial_side_diffuse_rgba(front_e, mats_dict, doc_uid=doc_uid)
                        if _rgb_key(cand_c) != _rgb_key(init_c):
                            dc_override = cand_c
                        else:
                            front_alpha_override = cand_c[3]
                            if abs(cand_c[3] - init_c[3]) > 1e-2:
                                back_alpha_override = cand_c[3]

                is_planar = isinstance(bf.Surface, Part.Plane)
                if is_planar:
                    bn = _brep_face_normal_tuple(bf) or (0.0, 0.0, 1.0)
                    front_n = (-bn[0], -bn[1], -bn[2]) if flipped else bn
                    front_tris = []
                    for a_i, b_i, c_i in raw_tris:
                        va, vb, vc = verts_mm[a_i], verts_mm[b_i], verts_mm[c_i]
                        cr = (vb - va).cross(vc - va)
                        if cr.x * front_n[0] + cr.y * front_n[1] + cr.z * front_n[2] < 0.0:
                            front_tris.append((a_i, c_i, b_i))
                        else:
                            front_tris.append((a_i, b_i, c_i))
                    front_nrms = [front_n] * len(verts_mm)
                    if back_e is None:
                        _emit_side(
                            front_e,
                            True,
                            verts_mm,
                            front_tris,
                            front_nrms,
                            face_1based,
                            dc_override=dc_override,
                            alpha_override=front_alpha_override,
                        )
                    else:
                        back_n = (-front_n[0], -front_n[1], -front_n[2])
                        back_tris = [(a_i, c_i, b_i) for a_i, b_i, c_i in front_tris]
                        back_nrms = [back_n] * len(verts_mm)
                        _emit_side(
                            front_e,
                            False,
                            verts_mm,
                            front_tris,
                            front_nrms,
                            face_1based,
                            dc_override=dc_override,
                            alpha_override=front_alpha_override,
                        )
                        _emit_side(
                            back_e,
                            False,
                            verts_mm,
                            back_tris,
                            back_nrms,
                            face_1based,
                            alpha_override=back_alpha_override,
                        )
                else:
                    raw_vn = []
                    for v_pt in verts_mm:
                        try:
                            u_p, v_p = bf.Surface.parameter(v_pt)
                            nv = bf.normalAt(u_p, v_p)
                            if nv.Length > 1e-12:
                                nv.normalize()
                                raw_vn.append((float(nv.x), float(nv.y), float(nv.z)))
                            else:
                                raw_vn.append((0.0, 0.0, 1.0))
                        except Exception:
                            raw_vn.append((0.0, 0.0, 1.0))
                    if flipped:
                        front_nrms = [(-nx, -ny, -nz) for nx, ny, nz in raw_vn]
                    else:
                        front_nrms = raw_vn
                    front_tris = []
                    for a_i, b_i, c_i in raw_tris:
                        va, vb, vc = verts_mm[a_i], verts_mm[b_i], verts_mm[c_i]
                        cr = (vb - va).cross(vc - va)
                        na, nb_v, nc_v = front_nrms[a_i], front_nrms[b_i], front_nrms[c_i]
                        mx = na[0] + nb_v[0] + nc_v[0]
                        my = na[1] + nb_v[1] + nc_v[1]
                        mz = na[2] + nb_v[2] + nc_v[2]
                        if cr.x * mx + cr.y * my + cr.z * mz < 0.0:
                            front_tris.append((a_i, c_i, b_i))
                        else:
                            front_tris.append((a_i, b_i, c_i))
                    if back_e is None:
                        _emit_side(
                            front_e,
                            True,
                            verts_mm,
                            front_tris,
                            front_nrms,
                            face_1based,
                            dc_override=dc_override,
                            alpha_override=front_alpha_override,
                        )
                    else:
                        back_nrms = [(-nx, -ny, -nz) for nx, ny, nz in front_nrms]
                        back_tris = [(a_i, c_i, b_i) for a_i, b_i, c_i in front_tris]
                        _emit_side(
                            front_e,
                            False,
                            verts_mm,
                            front_tris,
                            front_nrms,
                            face_1based,
                            dc_override=dc_override,
                            alpha_override=front_alpha_override,
                        )
                        _emit_side(
                            back_e,
                            False,
                            verts_mm,
                            back_tris,
                            back_nrms,
                            face_1based,
                            alpha_override=back_alpha_override,
                        )

            self._had_unresolved_textures = unresolved[0]

            poly_group = coin.SoSeparator()
            poff = coin.SoPolygonOffset()
            poff.factor = 1.0
            poff.units = 1.0
            poly_group.addChild(poff)
            batch_seq = [0]

            def _add_solid_batch(double_sided, sb):
                sep = coin.SoSeparator()
                hints = coin.SoShapeHints()
                hints.vertexOrdering = coin.SoShapeHints.COUNTERCLOCKWISE
                hints.shapeType = (
                    coin.SoShapeHints.UNKNOWN_SHAPE_TYPE if double_sided else coin.SoShapeHints.SOLID
                )
                sep.addChild(hints)
                mat = coin.SoMaterial()
                mat.diffuseColor.setValues(0, len(sb["colors"]), sb["colors"])
                mat.transparency.setValues(0, len(sb["transp"]), sb["transp"])
                sep.addChild(mat)
                mbind = coin.SoMaterialBinding()
                mbind.value = coin.SoMaterialBinding.PER_FACE
                sep.addChild(mbind)
                coords = coin.SoCoordinate3()
                coords.point.setValues(0, len(sb["pts"]), sb["pts"])
                sep.addChild(coords)
                nrm = coin.SoNormal()
                nrm.vector.setValues(0, len(sb["nrms"]), sb["nrms"])
                sep.addChild(nrm)
                nbind = coin.SoNormalBinding()
                nbind.value = coin.SoNormalBinding.PER_VERTEX_INDEXED
                sep.addChild(nbind)
                fset = coin.SoIndexedFaceSet()
                bname = f"OpenSKPFaceBatch_{batch_seq[0]}"
                batch_seq[0] += 1
                fset.setName(bname)
                self._face_pick_map[bname] = sb["faces"]
                fset.coordIndex.setValues(0, len(sb["idx"]), sb["idx"])
                fset.normalIndex.setValues(0, len(sb["idx"]), sb["idx"])
                sep.addChild(fset)
                poly_group.addChild(sep)

            def _add_tex_batch(double_sided, tb):
                sep = coin.SoSeparator()
                hints = coin.SoShapeHints()
                hints.vertexOrdering = coin.SoShapeHints.COUNTERCLOCKWISE
                hints.shapeType = (
                    coin.SoShapeHints.UNKNOWN_SHAPE_TYPE if double_sided else coin.SoShapeHints.SOLID
                )
                sep.addChild(hints)
                sep.addChild(tb["tex_node"])
                mat = coin.SoMaterial()
                mat.diffuseColor.setValue(1.0, 1.0, 1.0)
                op = tb["eff_opacity"]
                if op < 1.0 - 1e-6:
                    mat.transparency.setValue(1.0 - op)
                sep.addChild(mat)
                coords = coin.SoCoordinate3()
                coords.point.setValues(0, len(tb["pts"]), tb["pts"])
                sep.addChild(coords)
                nrm = coin.SoNormal()
                nrm.vector.setValues(0, len(tb["nrms"]), tb["nrms"])
                sep.addChild(nrm)
                nbind = coin.SoNormalBinding()
                nbind.value = coin.SoNormalBinding.PER_VERTEX_INDEXED
                sep.addChild(nbind)
                tcoords = coin.SoTextureCoordinate2()
                tcoords.point.setValues(0, len(tb["uvs"]), tb["uvs"])
                sep.addChild(tcoords)
                tbind = coin.SoTextureCoordinateBinding()
                tbind.value = coin.SoTextureCoordinateBinding.PER_VERTEX_INDEXED
                sep.addChild(tbind)
                fset = coin.SoIndexedFaceSet()
                bname = f"OpenSKPFaceBatch_{batch_seq[0]}"
                batch_seq[0] += 1
                fset.setName(bname)
                self._face_pick_map[bname] = tb["faces"]
                fset.coordIndex.setValues(0, len(tb["idx"]), tb["idx"])
                fset.normalIndex.setValues(0, len(tb["idx"]), tb["idx"])
                fset.textureCoordIndex.setValues(0, len(tb["idx"]), tb["idx"])
                sep.addChild(fset)
                poly_group.addChild(sep)

            for pass_translucent in (False, True):
                for ds, sb in solid_batches.items():
                    if bool(sb["any_translucent"]) == pass_translucent:
                        _add_solid_batch(ds, sb)
                for (_mk, ds, _op_r), tb in tex_batches.items():
                    if bool(tb["translucent"]) == pass_translucent:
                        _add_tex_batch(ds, tb)
            self.tex_root.addChild(poly_group)

            edges = shape.Edges
            if edges:
                raw_soft = payload.get("soft")
                soft_set = (
                    {tuple(s) for s in raw_soft if isinstance(s, (list, tuple)) and len(s) == 3}
                    if isinstance(raw_soft, list)
                    else set()
                )
                line_pts = []
                line_idx = []
                edge_1based_map = []
                for e_idx0, edge in enumerate(edges):
                    try:
                        if _is_straight_edge(edge):
                            p0 = edge.valueAt(edge.FirstParameter)
                            p1 = edge.valueAt(edge.LastParameter)
                            if soft_set:
                                mk = (
                                    round(0.5 * (p0.x + p1.x), 1),
                                    round(0.5 * (p0.y + p1.y), 1),
                                    round(0.5 * (p0.z + p1.z), 1),
                                )
                                if mk in soft_set:
                                    continue
                            base = len(line_pts)
                            line_pts.append((p0.x, p0.y, p0.z))
                            line_pts.append((p1.x, p1.y, p1.z))
                            line_idx.extend((base, base + 1, -1))
                            edge_1based_map.append(e_idx0 + 1)
                        else:
                            pts_e = list(edge.discretize(Number=25))
                            if len(pts_e) >= 2:
                                base = len(line_pts)
                                for pv in pts_e:
                                    line_pts.append((pv.x, pv.y, pv.z))
                                line_idx.extend(range(base, base + len(pts_e)))
                                line_idx.append(-1)
                                edge_1based_map.append(e_idx0 + 1)
                    except Exception as exc:
                        App.Console.PrintLog(f"openskp: failed to discretize edge {e_idx0 + 1} for textured display: {exc}\n")
                        continue
                if line_pts and line_idx:
                    lsep = coin.SoSeparator()
                    lm = coin.SoLightModel()
                    lm.model = coin.SoLightModel.BASE_COLOR
                    lsep.addChild(lm)
                    if line_w > 0.0:
                        dstyle = coin.SoDrawStyle()
                        dstyle.lineWidth = line_w
                        lsep.addChild(dstyle)
                    lmat = coin.SoMaterial()
                    lmat.diffuseColor.setValue(line_rgb[0], line_rgb[1], line_rgb[2])
                    lsep.addChild(lmat)
                    lcoords = coin.SoCoordinate3()
                    lcoords.point.setValues(0, len(line_pts), line_pts)
                    lsep.addChild(lcoords)
                    lset = coin.SoIndexedLineSet()
                    lset.setName("OpenSKPEdgeBatch")
                    self._edge_pick_map = edge_1based_map
                    lset.coordIndex.setValues(0, len(line_idx), line_idx)
                    lsep.addChild(lset)
                    self.tex_root.addChild(lsep)
        finally:
            self._replace_held_tex_keys(new_held_keys)

def release_doc_coin_caches(doc_uid, clear_all=False):
    """Releases Coin ``SoTexture2`` registry entries for ``doc_uid`` (or all)."""
    _LIVE_COIN_TEX_NODES.release_doc(doc_uid)
    if clear_all:
        _LIVE_COIN_TEX_NODES.clear()


def attach_store_view_provider(store_fp):
    """Attaches ``_TextureStoreViewProviderProxy`` and hides the store in GUI."""
    if not App.GuiUp or store_fp is None:
        return
    vobj = getattr(store_fp, "ViewObject", None)
    if vobj is None:
        return
    if not isinstance(getattr(vobj, "Proxy", None), _TextureStoreViewProviderProxy):
        _TextureStoreViewProviderProxy(vobj)
    vobj.Visibility = False
    if hasattr(vobj, "ShowInTree"):
        try:
            vobj.ShowInTree = False
        except Exception as exc:
            App.Console.PrintLog(f"openskp: could not hide texture store from tree view: {exc}\n")


def notify_store_view_providers(store_fp):
    """Rebuilds textured ViewProviders waiting on ``store_fp``'s images."""
    if not App.GuiUp or store_fp is None:
        return
    for in_obj in getattr(store_fp, "InList", ()) or ():
        iv = getattr(in_obj, "ViewObject", None)
        vp = getattr(iv, "Proxy", None) if iv is not None else None
        if isinstance(vp, _TexturedViewProviderProxy) and getattr(vp, "_had_unresolved_textures", False):
            vp._rebuild_if_needed(in_obj)


def attach_textured_view_provider(obj, colors):
    """Attaches ``_TexturedViewProviderProxy`` and activates ``"Textured"`` mode."""
    if not App.GuiUp or obj is None:
        return
    vobj = getattr(obj, "ViewObject", None)
    if vobj is None:
        return
    shape = getattr(obj, "Shape", None)
    if shape is not None and not shape.isNull() and len(colors) == len(shape.Faces):
        vobj.DiffuseColor = colors
    _TexturedViewProviderProxy(vobj)
    try:
        vobj.DisplayMode = "Textured"
    except Exception as exc:
        App.Console.PrintLog(f"openskp: could not activate Textured display mode: {exc}\n")


def ensure_textured_view_provider(fp, on_restore=False):
    """Ensures ``fp.ViewObject`` carries ``_TexturedViewProviderProxy`` in GUI."""
    vobj = getattr(fp, "ViewObject", None)
    if vobj is None:
        return
    vp = getattr(vobj, "Proxy", None)
    if not isinstance(vp, _TexturedViewProviderProxy):
        doc_uid = _doc_uid(getattr(fp, "Document", None))
        shape = getattr(fp, "Shape", None)
        n_faces = len(shape.Faces) if (shape is not None and not shape.isNull()) else 0
        cur_dc = tuple(getattr(vobj, "DiffuseColor", ()) or ())
        if n_faces and len(cur_dc) != n_faces:
            payload = _parse_face_uvs_payload(getattr(fp, "SketchUpFaceUVsJSON", "") or "")
            recs = payload.get("faces") if payload is not None else ()
            if len(recs) == n_faces:
                mats_dict, _ = _resolve_object_materials_and_blobs(fp)
                restored_colors = [_initial_side_diffuse_rgba(r[0], mats_dict, doc_uid=doc_uid) for r in recs]
                try:
                    vobj.DiffuseColor = restored_colors
                except Exception as exc:
                    App.Console.PrintLog(f"openskp: could not restore DiffuseColor on textured ViewObject: {exc}\n")
        _TexturedViewProviderProxy(vobj)
        try:
            vobj.DisplayMode = "Textured"
        except Exception as exc:
            App.Console.PrintLog(f"openskp: could not set Textured display mode on ViewObject: {exc}\n")
    else:
        vp._rebuild_if_needed(fp)
        if on_restore:
            want_mode = getattr(vp, "_restored_mode", None)
            if want_mode == "Textured":
                vp._restored_mode = None
                vp._switching_for_save = True
                try:
                    vobj.DisplayMode = "Textured"
                except Exception as exc:
                    App.Console.PrintLog(f"openskp: could not restore Textured display mode: {exc}\n")
                finally:
                    vp._switching_for_save = False


def restore_doc_modes(observer, uid):
    """Restores ``"Textured"`` display mode after ``.FCStd`` save finishes."""
    entry = observer._saved_modes.pop(uid, None)
    if not entry:
        return
    doc_name, names = entry
    try:
        doc = App.getDocument(doc_name)
    except Exception:
        doc = None
    if doc is None or _doc_uid(doc) != uid:
        return
    for name in names:
        obj = doc.getObject(name)
        vobj = getattr(obj, "ViewObject", None) if obj is not None else None
        vp = getattr(vobj, "Proxy", None) if vobj is not None else None
        if vobj is not None and isinstance(vp, _TexturedViewProviderProxy):
            vp._switching_for_save = True
            try:
                vobj.DisplayMode = "Textured"
            except Exception as exc:
                App.Console.PrintLog(f"openskp: could not restore Textured display mode after save: {exc}\n")
            finally:
                vp._switching_for_save = False


def handle_start_save_document(observer, doc):
    """Switches ``"Textured"`` ViewProviders to ``"Flat Lines"`` during save so
    saved ``.FCStd`` files store a standard FreeCAD display mode and open
    cleanly without the add-on installed.

    Normal saves restore ``"Textured"`` in ``slotFinishSaveDocument``; a failed
    or aborted save relies on the zero-delay ``QTimer.singleShot`` callback
    scheduled below to restore the user's display mode on the next event-loop
    turn."""
    uid = _doc_uid(doc)
    switched = []
    for obj in getattr(doc, "Objects", ()):
        vobj = getattr(obj, "ViewObject", None)
        vp = getattr(vobj, "Proxy", None) if vobj is not None else None
        if vobj is not None and isinstance(vp, _TexturedViewProviderProxy):
            try:
                if vobj.DisplayMode == "Textured":
                    vp._user_display_mode = "Textured"
                    vp._switching_for_save = True
                    try:
                        vobj.DisplayMode = "Flat Lines"
                    finally:
                        vp._switching_for_save = False
                    switched.append(obj.Name)
                else:
                    vp._user_display_mode = str(vobj.DisplayMode)
            except Exception as exc:
                App.Console.PrintLog(f"openskp: could not switch DisplayMode for save on {obj.Name}: {exc}\n")
    if switched:
        observer._saved_modes[uid] = (doc.Name, switched)
        try:
            from PySide import QtCore

            # Also acts as fallback restoration if saving fails before slotFinishSaveDocument fires.
            QtCore.QTimer.singleShot(0, lambda u=uid: observer._restore_doc_modes(u))
        except Exception as exc:
            App.Console.PrintLog(f"openskp: could not schedule post-save display-mode restore timer: {exc}\n")


def handle_deleted_object(obj):
    """Releases Coin texture refs held by a deleted textured ViewProvider."""
    vobj = getattr(obj, "ViewObject", None) if obj is not None else None
    vp = getattr(vobj, "Proxy", None) if vobj is not None else None
    if isinstance(vp, _TexturedViewProviderProxy):
        vp._replace_held_tex_keys(set())
