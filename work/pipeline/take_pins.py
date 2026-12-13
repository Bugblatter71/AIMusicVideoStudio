"""Pinned-take tracking and active-render guards for manual take activations."""

from __future__ import annotations

import hashlib
import json
import shutil
import time
from pathlib import Path
from typing import Any

from .media_utils import _file_sha256, _sha256, render_settings_of


def copy_strip_isolated(src: Path, dst: Path) -> None:
    """Copies a strip JPEG to a fresh inode so overwriting an active strip never corrupts vault strips."""
    src, dst = Path(src), Path(dst)
    if not src.is_file():
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    for att in range(6):
        try:
            dst.unlink(missing_ok=True)
            shutil.copy2(str(src), str(dst))
            return
        except PermissionError:
            if att < 5:
                time.sleep(0.08)
                continue
            raise


def compute_scene_chunks_sig(sc: dict | None, ctx: Any = None) -> str:
    """Returns a deterministic digest of chunk definitions and chunk anchor hashes for pin invalidation."""
    if not isinstance(sc, dict):
        return ""
    chunks = [c for c in (sc.get("chunks") or []) if isinstance(c, dict)]
    if not chunks:
        return ""
    norm_chunks: list[dict[str, Any]] = []
    for idx, ch in enumerate(chunks, 1):
        entry: dict[str, Any] = {
            "id": str(ch.get("id") or f"c{idx:02d}"),
            "start_offset": ch.get("start_offset"),
            "end_offset": ch.get("end_offset"),
            "prompt": ch.get("prompt"),
            "seed": ch.get("seed"),
            "stem": ch.get("stem"),
            "anchor": ch.get("anchor"),
            "anchor_end": ch.get("anchor_end"),
            "cut": bool(ch.get("cut")),
            "image_refs": ch.get("image_refs"),
            "crt_screen_from_start": ch.get("crt_screen_from_start"),
        }
        if ctx is not None:
            for ak in ("anchor", "anchor_end"):
                av = str(ch.get(ak) or "").strip()
                if av:
                    try:
                        _, ap = ctx.resolve_anchor_path(av)
                        if ap.is_file():
                            entry[f"{ak}_sha"] = _file_sha256(ap)
                    except Exception:
                        pass
        norm_chunks.append(entry)
    payload = {"chunks": norm_chunks, "seam_settings": sc.get("seam_settings") or {}}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:16]


def compute_scene_pin_context(
    proj_dir: Path, config_file: Path, sid: str, pass_num: int | None, out_name: str, sc: dict | None,
) -> dict[str, Any]:
    """Computes current task hashes, anchor hashes, chunk digest, and asset floor mtime for a manually restored take."""
    res: dict[str, Any] = {
        "cur_task_hash": "",
        "cur_valid_hashes": [],
        "anchor_hashes": {},
        "chunks_sig": compute_scene_chunks_sig(sc),
        "floor_mtime": 0.0,
        "task_settings": {},
    }
    if not config_file or not Path(config_file).is_file():
        return res
    try:
        from .context import ProjectContext
        from .ltx_refs import collect_scene_active_ref_paths
        from .prompts import compile_modular_scene_prompt
        from .seam_pipeline import collect_scene_chunk_anchor_paths
        from .stage2_hashes import compute_project_task_hashes

        ctx = ProjectContext(Path(config_file))
        sc_live = next((s for s in (ctx.scenes or []) if s.get("id") == sid), None) or sc
        if not isinstance(sc_live, dict):
            return res
        h_map = compute_project_task_hashes(ctx)
        vh = list(h_map.get(out_name) or ())
        res["cur_task_hash"] = vh[0] if vh else ""
        res["cur_valid_hashes"] = vh[:6]
        res["chunks_sig"] = compute_scene_chunks_sig(sc_live, ctx=ctx)

        floor_mt = 0.0
        a_hashes: dict[str, str] = {}
        anchor_pairs: list[tuple[str, Path]] = []
        for ak in ("anchor", "anchor_end"):
            if ak == "anchor_end" and pass_num == 2:
                continue
            av = str(sc_live.get(ak) or "").strip()
            if av:
                aid, ap = ctx.resolve_anchor_path(av)
                anchor_pairs.append((aid, ap))
        if pass_num != 2 and sc_live.get("chunks"):
            anchor_pairs.extend(collect_scene_chunk_anchor_paths(ctx, sc_live))
        for aid, ap in anchor_pairs:
            if ap and ap.is_file():
                a_hashes[aid] = _file_sha256(ap)
                floor_mt = max(floor_mt, ap.stat().st_mtime + 2.0)

        vrspec = ctx.resolve_video_renderer(sc_live, pass_num=pass_num)[1]
        raw_p = compile_modular_scene_prompt(sc_live, pass_num=pass_num)
        for rp in collect_scene_active_ref_paths(ctx, sc_live, vrspec, raw_p, pass_num=pass_num):
            if rp.is_file():
                floor_mt = max(floor_mt, rp.stat().st_mtime + 2.0)
        if pass_num != 2 and sc_live.get("chunks"):
            for ch in sc_live["chunks"]:
                if isinstance(ch, dict):
                    ch_p = str(ch.get("prompt") or "").strip() or raw_p
                    for rp in collect_scene_active_ref_paths(ctx, sc_live, vrspec, ch_p, pass_num=None, ch=ch):
                        if rp.is_file():
                            floor_mt = max(floor_mt, rp.stat().st_mtime + 2.0)
        res["anchor_hashes"] = a_hashes
        res["floor_mtime"] = floor_mt
        vshared = getattr(ctx, "video_shared_cfg", None) or {}
        t_stub = {
            **{k: vshared[k] for k in vshared if k not in ("custom_settings",)},
            **{k: vrspec[k] for k in vrspec if k not in ("custom_settings",)},
            "custom_settings": dict(vrspec.get("custom_settings", vshared.get("custom_settings", {})) or {}),
            "model_type": vrspec.get("model_type", ""),
        }
        res["task_settings"] = render_settings_of(t_stub, base_dir=proj_dir)
    except Exception:
        pass
    return res


def record_take_pin(sc_entry: dict, pkey: str, take_obj: dict, pin_ctx: dict[str, Any]) -> dict[str, Any]:
    """Stores an explicit user take pin on `sc_entry` so background queue checks keep this take active until edited."""
    pin = {
        "take_id": take_obj.get("take_id"),
        "take_number": take_obj.get("take_number"),
        "out_name": take_obj.get("out_name"),
        "pass_num": take_obj.get("pass_num"),
        "cur_task_hash": str(pin_ctx.get("cur_task_hash") or ""),
        "cur_valid_hashes": list(pin_ctx.get("cur_valid_hashes") or ()),
        "take_task_hash": str(take_obj.get("task_hash") or ""),
        "chunks_sig": str(pin_ctx.get("chunks_sig") or ""),
        "anchor_hashes": dict(pin_ctx.get("anchor_hashes") or {}),
        "settings_sig": _sha256(pin_ctx["task_settings"]) if pin_ctx.get("task_settings") else "",
        "pinned_at": round(time.time(), 3),
    }
    sc_entry.setdefault("pinned_takes", {})[pkey] = pin
    return pin


def clear_take_pin(sc_entry: dict | None, pkey: str | None = None, *, take_id: str | None = None) -> None:
    """Removes a take pin for `pkey` (or all passes if `pkey` is None), optionally scoped to `take_id`."""
    if not isinstance(sc_entry, dict):
        return
    pins = sc_entry.get("pinned_takes")
    if not isinstance(pins, dict):
        return
    if pkey is None:
        for k in list(pins.keys()):
            if take_id is None or (pins.get(k) or {}).get("take_id") == take_id:
                pins.pop(k, None)
    else:
        cur = pins.get(pkey)
        if isinstance(cur, dict) and (take_id is None or cur.get("take_id") == take_id):
            pins.pop(pkey, None)
    if not pins:
        sc_entry.pop("pinned_takes", None)


def is_pinned_take_current(
    sc_entry: dict | None,
    pass_num: int | None,
    cur_valid_hashes: tuple | list = (),
    *,
    cur_sc: dict | None = None,
    disk_anchor_hashes: dict | None = None,
    ctx: Any = None,
) -> dict[str, Any] | None:
    """Returns the active pin metadata if the scene/pass was manually pinned and remains unedited since pinning."""
    if not isinstance(sc_entry, dict):
        return None
    pkey = f"p{pass_num}" if pass_num is not None else "default"
    pin = (sc_entry.get("pinned_takes") or {}).get(pkey)
    if not isinstance(pin, dict) or not pin.get("take_id"):
        return None
    act_map = sc_entry.get("active_takes") or {}
    act_tid = act_map.get(pkey) or (sc_entry.get("active_take_id") if pass_num != 1 else None)
    if act_tid != pin.get("take_id"):
        return None

    vh_set = {str(h) for h in (cur_valid_hashes or ()) if h}
    if vh_set:
        pin_h = str(pin.get("cur_task_hash") or "")
        pin_valids = {str(h) for h in (pin.get("cur_valid_hashes") or ()) if h}
        tk_h = str(pin.get("take_task_hash") or "")
        if pin_h:
            if pin_h not in vh_set and not (pin_valids & vh_set):
                return None
        elif tk_h and tk_h not in vh_set:
            return None

    if cur_sc is not None and pin.get("chunks_sig") is not None:
        if compute_scene_chunks_sig(cur_sc, ctx=ctx) != pin.get("chunks_sig"):
            return None

    if isinstance(disk_anchor_hashes, dict):
        for aid, ah in (pin.get("anchor_hashes") or {}).items():
            if aid in disk_anchor_hashes and disk_anchor_hashes[aid] != ah:
                return None

    return pin


def find_active_render_conflict(srv: Any, slug: str, sid: str, pass_num: int | None = None) -> dict[str, Any] | None:
    """Returns active engine status if `sid` (or its target pass) is currently rendering so take activation won't collide."""
    if srv is None or not slug or not sid:
        return None
    active_map_fn = getattr(srv, "active_rendering_map", None)
    if not callable(active_map_fn):
        try:
            from ui.server_engines import active_rendering_map as active_map_fn
        except ImportError:
            try:
                from work.ui.server_engines import active_rendering_map as active_map_fn
            except ImportError:
                active_map_fn = None
    if not callable(active_map_fn):
        return None
    try:
        is_act, eng_map = active_map_fn(srv, slug)
    except Exception:
        return None
    if not is_act or not isinstance(eng_map, dict):
        return None
    sid_u = str(sid).strip().upper()
    for t_stem, st in eng_map.items():
        if not isinstance(st, dict) or st.get("stage", "scene") not in ("scene", None, ""):
            continue
        st_sid = str(st.get("scene_id") or "").strip().upper()
        stem_u = str(t_stem or "").strip().upper()
        if st_sid != sid_u and not stem_u.startswith(f"{sid_u}_") and stem_u != sid_u:
            continue
        st_pass = st.get("pass")
        if st_pass is None:
            st_pass = 1 if "_PASS1" in stem_u else (2 if "_PASS2" in stem_u else None)
        if pass_num is None or st_pass is None or st_pass == pass_num:
            return st
    return None


def clear_scene_queue_curation_safe(srv: Any, proj_dir: Path, sid: str, promoted_passes: tuple) -> None:
    """Safely clears queued/skipped/failed curation state on restored passes."""
    clear_fn = None
    try:
        from ui.server_queue_history import clear_scene_queue_curation as clear_fn
    except ImportError:
        try:
            from work.ui.server_queue_history import clear_scene_queue_curation as clear_fn
        except ImportError:
            clear_fn = None
    if callable(clear_fn):
        clear_fn(srv, proj_dir, sid, passes=tuple(promoted_passes or (1, 2, None)))


def sid_fallback(t: dict) -> str:
    return str(t.get("scene_id") or "scene")


def _dedup_scene_takes(sc_entry: dict) -> bool:
    """Ensures every take in `sc_entry` has a unique take_id and sequential 1-based take_number."""
    takes = sc_entry.get("takes")
    if not isinstance(takes, list) or not takes:
        return False
    changed = False
    seen: set[str] = set()
    active_id = sc_entry.get("active_take_id")
    active_map = sc_entry.setdefault("active_takes", {})
    for idx, t in enumerate(takes):
        tid = str(t.get("take_id") or "")
        if not tid or tid in seen or tid in ("take_baseline", "take_baseline_default"):
            raw = f"{t.get('vault_rel_mp4') or t.get('out_name') or sid_fallback(t)}:{idx}"
            new_tid = f"take_{hashlib.sha1(raw.encode()).hexdigest()[:12]}"
            while new_tid in seen:
                new_tid = f"{new_tid}_{idx}"
            if tid and tid not in seen:
                if active_id == tid:
                    sc_entry["active_take_id"] = new_tid
                for pk, av in list(active_map.items()):
                    if av == tid:
                        active_map[pk] = new_tid
            t["take_id"] = new_tid
            changed = True
        seen.add(t["take_id"])
        if t.get("take_number") != idx + 1:
            t["take_number"] = idx + 1
            changed = True
    return changed


