"""REST endpoints & queue helpers for intra-scene sub-chunks and inter-scene seamless chaining."""

from __future__ import annotations

import copy
import json
import re
import threading
import time
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import unquote

try:
    from pipeline.context import ProjectContext
    from pipeline.seam_pipeline import evaluate_scene_chunks_status
    from pipeline.seamless_chain import (
        build_subdivided_chunks,
        normalize_seam_settings,
        resolve_overlap_frames,
        resolve_upstream_scene,
        restitch_scene_chunks,
        supports_video_continuation,
    )
    from pipeline.upscale import resolve_scene_canonical_stem
except ImportError:
    from work.pipeline.context import ProjectContext
    from work.pipeline.seam_pipeline import evaluate_scene_chunks_status
    from work.pipeline.seamless_chain import (
        build_subdivided_chunks,
        normalize_seam_settings,
        resolve_overlap_frames,
        resolve_upstream_scene,
        restitch_scene_chunks,
        supports_video_continuation,
    )
    from work.pipeline.upscale import resolve_scene_canonical_stem


def _match_chain_route(path: str) -> tuple[str, str, str] | None:
    """Matches `/api/project/<slug>/scene/<sid>/chunks[/action]` -> `(slug, sid, action)`."""
    if not path.startswith("/api/project/"):
        return None
    parts = [unquote(p) for p in path[len("/api/project/"):].strip("/").split("/") if p]
    if len(parts) not in (4, 5) or parts[1] != "scene" or parts[3] != "chunks":
        return None
    return parts[0], parts[2], (parts[4] if len(parts) == 5 else "")


_CHUNK_TAG_RE = re.compile(r"\((c\d{2,})(?:\s+(\d+)/(\d+))?\)", re.IGNORECASE)


def _resolve_live_chunk_info(jobs_dir: Path | None, out_name: str, srv: Any = None, force_active: bool = False) -> dict[str, Any] | None:
    """Reads live chunk progress from local engine_status JSONs without interrupting running GPU jobs."""
    if not jobs_dir or not jobs_dir.is_dir():
        return None
    if srv is not None and not force_active:
        eng_local = (getattr(srv, "engine_workers", {}).get("local", {}) or {})
        srv_running = bool(getattr(srv, "local_adhoc_busy", False) or eng_local.get("running") or getattr(srv, "queue_worker_active", False))
        if not srv_running:
            # Allow test-injected or freshly-written (<60s) active engine_status files to show as well
            pass
    cands = [
        jobs_dir / f"engine_status_local__{out_name}.json",
        jobs_dir / "engine_status_local.json",
        jobs_dir / "engine_status.json",
    ]
    now_ts = time.time()
    for p in cands:
        if not p.is_file():
            continue
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(d, dict) or d.get("state") not in ("rendering", "cancelling"):
            continue
        if srv is not None and not force_active:
            eng_local = (getattr(srv, "engine_workers", {}).get("local", {}) or {})
            srv_running = bool(getattr(srv, "local_adhoc_busy", False) or eng_local.get("running") or getattr(srv, "queue_worker_active", False))
            if not srv_running and (now_ts - p.stat().st_mtime) > 120.0:
                continue
        fn_stem = Path(str(d.get("output_filename") or d.get("filename") or "")).stem
        if out_name and fn_stem and fn_stem != out_name:
            continue
        if "chunk_id" in d and not str(d.get("chunk_id") or "").strip():
            return None
        cid = str(d.get("chunk_id") or "").strip().lower()
        c_idx, c_tot = d.get("chunk_index"), d.get("chunk_total")
        if not cid:
            m = _CHUNK_TAG_RE.search(f"{d.get('reason') or ''} {d.get('status_text') or ''}")
            if m:
                cid = m.group(1).lower()
                c_idx = int(m.group(2)) if m.group(2) else c_idx
                c_tot = int(m.group(3)) if m.group(3) else c_tot
        if cid:
            return {
                "chunk_id": cid,
                "chunk_index": int(c_idx) if c_idx else None,
                "chunk_total": int(c_tot) if c_tot else None,
                "pct": d.get("pct"),
                "step": d.get("step"),
                "total_steps": d.get("total_steps"),
                "phase": d.get("phase"),
                "raw_phase": d.get("raw_phase"),
                "status_text": d.get("status_text"),
                "started_at": d.get("started_at"),
            }
    return None


def _chunk_cache_fresh(
    st_ent: dict[str, Any] | None, s_off: float, e_off: float, mp4_ok: bool, cascade_stale: bool
) -> tuple[bool, bool]:
    """Returns `(is_fresh, next_cascade_stale)` checking chunk MP4 presence and stored offset match."""
    if cascade_stale or not mp4_ok:
        return False, True
    if not isinstance(st_ent, dict) or "start_offset" not in st_ent or "end_offset" not in st_ent:
        return True, False
    match = (
        abs(float(st_ent.get("start_offset", s_off)) - float(s_off)) <= 0.02
        and abs(float(st_ent.get("end_offset", e_off)) - float(e_off)) <= 0.02
    )
    return (match, not match)


def _load_anchor_hashes_for_ctx(ctx: Any, stored_anchor_hashes: dict[str, str] | None) -> dict[str, str]:
    if isinstance(stored_anchor_hashes, dict):
        return stored_anchor_hashes
    hp = getattr(ctx, "state_hashes_path", None) if ctx is not None else None
    if hp and Path(hp).is_file():
        try:
            data = json.loads(Path(hp).read_text(encoding="utf-8"))
            return data.get("anchor_file_hashes") or {}
        except Exception:
            pass
    return {}


def annotate_chain_queue_items(
    queue: list[dict],
    scene_by_id: dict[str, dict],
    ctx: Any = None,
    stored_anchor_hashes: dict[str, str] | None = None,
) -> None:
    """Attaches `continue_from`, `chunk_count`, and per-chunk progress metadata to Studio queue items."""
    if not isinstance(queue, list):
        return
    rdir = getattr(ctx, "renders_dir", None)
    jdir = getattr(ctx, "jobs_dir", None)
    can_eval = bool(ctx is not None and hasattr(ctx, "resolve_video_renderer"))
    a_hashes: dict[str, str] | None = stored_anchor_hashes
    for itm in queue:
        if not isinstance(itm, dict) or itm.get("stage") == "anchor":
            continue
        sid = str(itm.get("scene_id") or "")
        sc = scene_by_id.get(sid)
        if not sc:
            continue
        chunks = [c for c in (sc.get("chunks") or []) if isinstance(c, dict)]
        if chunks:
            itm["chunk_count"] = len(chunks)
            out_fn = str(itm.get("output_filename") or "")
            live = _resolve_live_chunk_info(jdir, out_fn, force_active=True) if itm.get("status") == "rendering" else None
            c_prog: list[dict[str, Any]] = []
            done_n = 0
            if can_eval and out_fn:
                if a_hashes is None:
                    a_hashes = _load_anchor_hashes_for_ctx(ctx, None)
                ev = evaluate_scene_chunks_status(
                    ctx, sc, out_fn,
                    live_cid=str((live or {}).get("chunk_id") or ""),
                    stored_anchor_hashes=a_hashes,
                    scene_is_stale=bool(itm.get("needs_render") or itm.get("status") != "completed"),
                )
                for c in ev["chunks"]:
                    if c["rendering"] and live:
                        c_prog.append({"id": c["id"], "status": "rendering", "pct": live.get("pct"), "raw_phase": live.get("raw_phase"), "step": live.get("step"), "total_steps": live.get("total_steps")})
                    elif c["rendered"]:
                        done_n += 1
                        c_prog.append({"id": c["id"], "status": "rendered", "frames": int(c.get("frames") or 0)})
                    else:
                        ent_p: dict[str, Any] = {"id": c["id"], "status": "pending"}
                        if c.get("stale_reason"):
                            ent_p["stale_reason"] = c["stale_reason"]
                        c_prog.append(ent_p)
            else:
                cdir = (rdir / "chunks" / sid) if rdir else None
                cstate: dict[str, Any] = {}
                if cdir and (cdir / "chunk_state.json").is_file():
                    try:
                        cstate = (json.loads((cdir / "chunk_state.json").read_text(encoding="utf-8")).get("chunks") or {})
                    except Exception:
                        cstate = {}
                cascade_stale = False
                for i, ch in enumerate(chunks, 1):
                    cid = str(ch.get("id") or f"c{i:02d}")
                    s_off = float(ch.get("start_offset", 0.0))
                    e_off = float(ch.get("end_offset", 5.0))
                    is_live = bool(live and live["chunk_id"].lower() == cid.lower())
                    mp4_ok = bool(cdir and out_fn and (cdir / f"{out_fn}__{cid}.mp4").is_file() and (cdir / f"{out_fn}__{cid}.mp4").stat().st_size > 1000)
                    if is_live:
                        cascade_stale = True
                        c_prog.append({"id": cid, "status": "rendering", "pct": live.get("pct"), "raw_phase": live.get("raw_phase"), "step": live.get("step"), "total_steps": live.get("total_steps")})
                    else:
                        fresh, cascade_stale = _chunk_cache_fresh(cstate.get(cid), s_off, e_off, mp4_ok, cascade_stale)
                        if fresh:
                            done_n += 1
                            c_prog.append({"id": cid, "status": "rendered", "frames": int((cstate.get(cid) or {}).get("frames") or 0)})
                        else:
                            c_prog.append({"id": cid, "status": "pending"})
            if itm.get("status") == "completed" and done_n == 0:
                for k in ("chunk_count", "chunks_progress", "chunk_done_count", "active_chunk"):
                    itm.pop(k, None)
            else:
                itm["chunks_progress"] = c_prog
                itm["chunk_done_count"] = done_n
                if live:
                    itm["active_chunk"] = live
                else:
                    itm.pop("active_chunk", None)
        else:
            for k in ("chunk_count", "chunks_progress", "chunk_done_count", "active_chunk"):
                itm.pop(k, None)
        up = resolve_upstream_scene(ctx, sc) if ctx is not None else None
        cf = str(sc.get("continue_from") or "").strip()
        if up is not None:
            itm["continue_from"] = up.get("id")
        elif cf and cf.lower() not in ("none", "off", "false", "null"):
            itm["continue_from"] = cf
        else:
            itm.pop("continue_from", None)


def enforce_continue_from_unit_order(units: list[list[dict]]) -> list[list[dict]]:
    """Ensures pending `continue_from` SceneUnits follow their pending upstream SceneUnits.
    Actively rendering units stay pinned ahead and completed/skipped items are untouched."""
    n = len(units)
    if n < 2:
        return units
    max_iters = n * n
    for _ in range(max_iters):
        pending_idx: dict[str, int] = {}
        for idx, u in enumerate(units):
            if any(x.get("stage") != "anchor" and (x.get("status") in ("queued", "rendering", "failed") or x.get("needs_render")) for x in u):
                sid_k = next((str(x.get("scene_id") or "").strip().upper() for x in u if x.get("stage") != "anchor" and x.get("scene_id")), "")
                if sid_k and sid_k not in pending_idx:
                    pending_idx[sid_k] = idx
        moved = False
        for i, u in enumerate(units):
            if any(x.get("status") == "rendering" for x in u):
                continue
            item0 = next((x for x in u if x.get("stage") != "anchor"), None)
            if not item0 or not (item0.get("status") in ("queued", "failed") or item0.get("needs_render")):
                continue
            up_sid = str(item0.get("continue_from") or "").strip().upper()
            up_idx = pending_idx.get(up_sid)
            if up_idx is not None and up_idx > i:
                units.insert(up_idx, units.pop(i))
                moved = True
                break
        if not moved:
            break
    return units


def cascade_continue_from_dependents(items: list[dict], completed_sid: str) -> list[dict]:
    """Re-queues non-rendering downstream items whose `continue_from` matches `completed_sid`."""
    sid_u = str(completed_sid or "").strip().upper()
    if not sid_u or not isinstance(items, list):
        return []
    cascaded: list[dict] = []
    for it in items:
        if not isinstance(it, dict) or it.get("stage") == "anchor" or it.get("status") == "rendering":
            continue
        if str(it.get("continue_from") or "").strip().upper() != sid_u:
            continue
        cur_reason = str(it.get("reason") or "")
        if not (it.get("status") == "queued" and it.get("needs_render") and ("FORCED" in cur_reason or cur_reason.startswith("TARGETED"))):
            it.update({"status": "queued", "needs_render": True, "reason": f"UPSTREAM {sid_u} NEWER ON DISK"})
        it.pop("user_skipped_hash", None)
        it.pop("user_skipped_anchor_mtime", None)
        cascaded.append(it)
    return cascaded


def _scene_chunks_payload(ctx: ProjectContext, slug: str, sc: dict, srv: Any = None) -> dict[str, Any]:
    sid = sc["id"]
    vr_id, vrspec = ctx.resolve_video_renderer(sc)
    eff_bk = str(sc.get("backend") or ctx.raw.get("models", {}).get("default_backend") or "local").strip().lower()
    ok_cont, compat_reason = supports_video_continuation(vrspec, sc=sc, backend=eff_bk)
    seam_cfg = normalize_seam_settings(sc.get("seam_settings"))
    def_ov = resolve_overlap_frames(vrspec, seam_cfg)
    up_sc = resolve_upstream_scene(ctx, sc)
    res_str = ctx.resolve_scene_resolution(sc, vrspec)
    out_name, _, _ = resolve_scene_canonical_stem(sc, ctx.renders_dir, res_str)
    live = _resolve_live_chunk_info(getattr(ctx, "jobs_dir", None), out_name, srv=srv)

    a_hashes = _load_anchor_hashes_for_ctx(ctx, None)
    scene_stale_flag = False
    try:
        from pipeline.stage2_hashes import compute_project_task_hashes
        hp = getattr(ctx, "state_hashes_path", None)
        if hp and Path(hp).is_file():
            prev_t = (json.loads(Path(hp).read_text(encoding="utf-8")).get("tasks") or {}).get(out_name)
            cur_h = compute_project_task_hashes(ctx).get(out_name)
            if prev_t and cur_h and prev_t not in cur_h:
                scene_stale_flag = True
    except Exception:
        pass
    ev = evaluate_scene_chunks_status(
        ctx, sc, out_name,
        vrspec=vrspec, res_str=res_str,
        live_cid=str((live or {}).get("chunk_id") or ""),
        stored_anchor_hashes=a_hashes,
        scene_is_stale=scene_stale_flag,
    )
    out_chunks: list[dict[str, Any]] = []
    for c in ev["chunks"]:
        is_live = bool(c.get("rendering"))
        has_mp4 = bool(c.get("rendered"))
        ent = {
            "id": c["id"],
            "start_offset": c["start_offset"],
            "end_offset": c["end_offset"],
            "duration": c["duration"],
            "prompt": c["prompt"],
            "seed": c["seed"],
            "rendered": has_mp4,
            "rendering": is_live,
            "frames": c["frames"],
            "strip_url": f"/media/{slug}/renders/chunks/{sid}/{c['strip_name']}?t={c['strip_mtime']}" if c.get("strip_mtime") else "",
            "clip_url": f"/media/{slug}/renders/chunks/{sid}/{c['mp4_name']}?t={c['mp4_mtime']}" if has_mp4 and c.get("mp4_mtime") else "",
            "stale_reason": c.get("stale_reason", ""),
        }
        if is_live and live:
            for lk in ("pct", "step", "total_steps", "phase", "raw_phase", "status_text", "started_at"):
                if live.get(lk) is not None:
                    ent[lk] = live[lk]
        out_chunks.append(ent)

    return {
        "success": True,
        "slug": slug,
        "scene_id": sid,
        "renderer_id": vr_id,
        "model_type": vrspec.get("model_type"),
        "supported": ok_cont,
        "compat_reason": compat_reason,
        "continue_from": sc.get("continue_from") or "",
        "upstream_scene_id": up_sc.get("id") if up_sc else "",
        "seam_settings": seam_cfg,
        "default_overlap": def_ov,
        "active_chunk": live,
        "chunks": out_chunks,
    }


def handle_chain_get(handler, srv, path: str, parsed, require_project) -> bool:
    route = _match_chain_route(path)
    if route is None:
        return False
    slug, sid, action = route
    if action:
        return False
    proj_dir, cfg_file = require_project(handler, srv, slug)
    if not proj_dir:
        return True
    try:
        ctx = ProjectContext(cfg_file)
        sc = next((s for s in ctx.scenes if str(s.get("id") or "").upper() == sid.upper()), None)
        if not sc:
            handler.send_error_json(f"Scene '{sid}' not found", status=HTTPStatus.NOT_FOUND)
            return True
        handler.send_json(_scene_chunks_payload(ctx, slug, sc, srv=srv))
    except Exception as exc:
        handler.send_error_json(str(exc), status=HTTPStatus.INTERNAL_SERVER_ERROR)
    return True


def _invalidate_chunk_disk_cache(cfg_file: Path, sid: str, cids: list[str]) -> None:
    """Deletes stale cached chunk MP4/tail/strip files and chunk_state entries for invalidated IDs."""
    cdir = cfg_file.parent / "work" / "renders" / "chunks" / sid
    drop = {str(c or "").strip().lower() for c in (cids or []) if str(c or "").strip()}
    if not cdir.is_dir() or not drop:
        return
    for p in list(cdir.iterdir()):
        if not p.is_file():
            continue
        nm = p.name.lower()
        if "__" not in nm:
            continue
        tail_part = nm.split("__", 1)[1]
        if any(tail_part.startswith(f"{d}.") or tail_part.startswith(f"{d}_") for d in drop):
            try:
                p.unlink()
            except OSError:
                pass
    cstate_f = cdir / "chunk_state.json"
    if cstate_f.is_file():
        try:
            cs = json.loads(cstate_f.read_text(encoding="utf-8"))
            if isinstance(cs, dict) and isinstance(cs.get("chunks"), dict):
                for dk in [k for k in cs["chunks"] if str(k).strip().lower() in drop]:
                    cs["chunks"].pop(dk, None)
                cs.pop("scene_hash", None)
                cs.pop("hash", None)
                cs["complete"] = False
                cstate_f.write_text(json.dumps(cs, indent=2), encoding="utf-8")
        except Exception:
            pass


def remove_scene_chunk(sc: dict, *, chunk_id: str = "", chunk_index: int | None = None) -> tuple[str, list[str]]:
    """Removes an individual chunk from `sc['chunks']`, merging duration into neighbor and renumbering IDs.
    Reverts to unchunked mode (`sc.pop('chunks')`) if fewer than 2 chunks remain.
    Returns `(removed_chunk_id, invalidated_chunk_ids)`.
    """
    raw = [copy.deepcopy(c) for c in (sc.get("chunks") or []) if isinstance(c, dict)]
    if not raw:
        raise ValueError(f"Scene '{sc.get('id', '')}' has no chunks to remove")
    rm_idx: int | None = None
    cid_target = str(chunk_id or "").strip().upper()
    if cid_target:
        rm_idx = next((i for i, c in enumerate(raw) if str(c.get("id") or f"c{i + 1:02d}").strip().upper() == cid_target), None)
    if rm_idx is None and chunk_index is not None:
        try:
            idx_val = int(chunk_index)
            if 0 <= idx_val < len(raw):
                rm_idx = idx_val
        except (TypeError, ValueError):
            pass
    if rm_idx is None:
        raise ValueError(f"Chunk '{chunk_id or chunk_index}' not found on scene '{sc.get('id', '')}'")

    removed_cid = str(raw[rm_idx].get("id") or f"c{rm_idx + 1:02d}")
    if len(raw) <= 2:
        inval = [str(c.get("id") or f"c{i:02d}") for i, c in enumerate(raw, 1)]
        surv = raw[1 - rm_idx] if len(raw) == 2 else None
        sc.pop("chunks", None)
        if surv is not None:
            if not str(sc.get("prompt") or "").strip() and str(surv.get("prompt") or "").strip():
                sc["prompt"] = surv["prompt"]
            if rm_idx == 0 and str(surv.get("anchor") or "").strip() and not str(sc.get("anchor") or "").strip():
                sc["anchor"] = surv["anchor"]
        return removed_cid, inval

    affected_start = max(0, rm_idx - 1) if rm_idx > 0 else 0
    old_inval = [str(c.get("id") or f"c{i:02d}") for i, c in enumerate(raw, 1) if (i - 1) >= affected_start]
    if rm_idx > 0:
        raw[rm_idx - 1]["end_offset"] = raw[rm_idx].get("end_offset", raw[rm_idx - 1].get("end_offset"))
    else:
        raw[1]["start_offset"] = raw[0].get("start_offset", 0.0)
    raw.pop(rm_idx)
    for i, ch in enumerate(raw, 1):
        ch["id"] = f"c{i:02d}"
    sc["chunks"] = raw
    new_inval = [str(ch["id"]) for ch in raw[affected_start:]]
    return removed_cid, list(dict.fromkeys([*old_inval, *new_inval]))


def _commit_chunks_mutation(
    handler, srv, cfg_file: Path, slug: str, sid: str, data: dict, *, invalidate_cids: list[str] | None = None
) -> None:
    if hasattr(srv, "backup_project_json"):
        srv.backup_project_json(cfg_file)
    cfg_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
    if invalidate_cids:
        _invalidate_chunk_disk_cache(cfg_file, sid, invalidate_cids)
    try:
        srv.compute_fast_project_queue(slug, force_recheck=False)
    except Exception:
        pass
    ctx = ProjectContext(cfg_file)
    ctx_sc = next(s for s in ctx.scenes if str(s.get("id") or "").upper() == sid.upper())
    res_payload = _scene_chunks_payload(ctx, slug, ctx_sc, srv=srv)
    res_payload["project"] = data
    handler.send_json(res_payload)


def handle_chain_post(handler, srv, path: str, body: dict | None, require_project) -> bool:
    route = _match_chain_route(path)
    if route is None:
        return False
    slug, sid, action = route
    proj_dir, cfg_file = require_project(handler, srv, slug)
    if not proj_dir:
        return True
    payload = body or {}

    try:
        data = json.loads(cfg_file.read_text(encoding="utf-8"))
        sc = next((s for s in data.get("scenes", []) if str(s.get("id") or "").upper() == sid.upper()), None)
        if not sc:
            handler.send_error_json(f"Scene '{sid}' not found", status=HTTPStatus.NOT_FOUND)
            return True

        if action == "subdivide":
            if sc.get("locked"):
                handler.send_error_json(f"Scene '{sid}' is locked", status=HTTPStatus.CONFLICT)
                return True
            by_dur = payload.get("duration_s") is not None
            val = float(payload["duration_s"]) if by_dur else int(payload.get("count") or 4)
            old_cids = [str(c.get("id") or f"c{i:02d}") for i, c in enumerate(sc.get("chunks") or [], 1) if isinstance(c, dict)]
            sc["chunks"] = build_subdivided_chunks(sc, val, by_duration=by_dur)
            inval = list(dict.fromkeys([*old_cids, *[str(c["id"]) for c in sc["chunks"]]]))
            _commit_chunks_mutation(handler, srv, cfg_file, slug, sid, data, invalidate_cids=inval)
            return True

        if action == "clear":
            if sc.get("locked"):
                handler.send_error_json(f"Scene '{sid}' is locked", status=HTTPStatus.CONFLICT)
                return True
            old_cids = [str(c.get("id") or f"c{i:02d}") for i, c in enumerate(sc.get("chunks") or [], 1) if isinstance(c, dict)]
            sc.pop("chunks", None)
            _commit_chunks_mutation(handler, srv, cfg_file, slug, sid, data, invalidate_cids=old_cids)
            return True

        if action == "remove":
            if sc.get("locked"):
                handler.send_error_json(f"Scene '{sid}' is locked", status=HTTPStatus.CONFLICT)
                return True
            _, inval = remove_scene_chunk(
                sc,
                chunk_id=str(payload.get("chunk_id") or ""),
                chunk_index=payload.get("chunk_index"),
            )
            _commit_chunks_mutation(handler, srv, cfg_file, slug, sid, data, invalidate_cids=inval)
            return True

        if action == "restitch":
            ctx = ProjectContext(cfg_file)
            out = restitch_scene_chunks(ctx, sid)
            try:
                srv.compute_fast_project_queue(slug, force_recheck=False)
                srv.broadcast_log(f"[SeamlessChain] Re-stitched {sid} ({out['chunk_count']} chunks) -> {out['clip']}")
            except Exception:
                pass
            handler.send_json(out)
            return True

        if action == "render":
            from_cid = str(payload.get("from_chunk_id") or "").strip()
            cmd_args = [str(cfg_file), sid, "--skip-anchors", "--no-stitch", "--no-queue-sync"]
            if from_cid:
                cmd_args.extend(["--from-chunk", from_cid])
            if bool(payload.get("dummy_render") or getattr(srv, "dummy_render_mode", False)):
                cmd_args.append("--dummy")

            ctx_r = ProjectContext(cfg_file)
            sc_r = next((s for s in ctx_r.scenes if str(s.get("id") or "").upper() == sid.upper()), sc)
            _, vrspec_r = ctx_r.resolve_video_renderer(sc_r)
            out_name_r, _, _ = resolve_scene_canonical_stem(sc_r, ctx_r.renders_dir, ctx_r.resolve_scene_resolution(sc_r, vrspec_r))
            ch_list = [c for c in (sc_r.get("chunks") or []) if isinstance(c, dict)]
            first_cid = from_cid or (str(ch_list[0].get("id") or "c01") if ch_list else "c01")
            c_idx_r = next((i for i, c in enumerate(ch_list, 1) if str(c.get("id") or f"c{i:02d}").upper() == first_cid.upper()), 1)

            with srv.render_lock:
                local_busy = bool(
                    getattr(srv, "local_adhoc_busy", False)
                    or (getattr(srv, "engine_workers", {}).get("local", {}) or {}).get("running")
                )
                if local_busy:
                    handler.send_error_json(
                        "Local GPU engine is busy; wait for the active job or stop it first.",
                        status=HTTPStatus.CONFLICT,
                    )
                    return True
                srv.local_adhoc_busy = True
                if hasattr(srv, "engine_workers") and isinstance(srv.engine_workers.get("local"), dict):
                    srv.engine_workers["local"].update({
                        "running": True, "project": slug, "filename": f"{out_name_r}.mp4",
                        "output_filename": out_name_r, "started_at": round(time.time(), 3),
                    })

            try:
                try:
                    from . import server_engines as se
                except ImportError:
                    try:
                        from work.ui import server_engines as se
                    except ImportError:
                        import server_engines as se
                se.write_starting_slot_status(
                    proj_dir, "local", out_name_r, round(time.time(), 3),
                    reason=f"TARGETED ({first_cid} {c_idx_r}/{max(1, len(ch_list))})",
                    model=str(vrspec_r.get("model_type") or ""), frames=0, resolution=str(ctx_r.resolve_scene_resolution(sc_r, vrspec_r)),
                )
                q_file = ctx_r.jobs_dir / "v3_queue.json"
                if q_file.is_file():
                    q_items = se.read_queue_json_locked(srv, q_file)
                    for q_it in q_items:
                        if q_it.get("output_filename") == out_name_r or str(q_it.get("scene_id") or "").upper() == sid.upper():
                            q_it["status"] = "rendering"
                            q_it["reason"] = f"TARGETED ({first_cid} {c_idx_r}/{max(1, len(ch_list))})"
                            break
                    se.write_queue_json_locked(srv, q_file, q_items)
            except Exception:
                pass

            def _run_chunk_job():
                code = -1
                try:
                    code = srv.execute_single_render(cmd_args, slug, engine_tag="local", target_filename=out_name_r)
                    try:
                        srv.compute_fast_project_queue(slug, force_recheck=False)
                        if code == 0:
                            srv.broadcast_log(f"[CHUNKS_UPDATED] {json.dumps({'slug': slug, 'scene_id': sid})}")
                    except Exception:
                        pass
                finally:
                    with srv.render_lock:
                        srv.local_adhoc_busy = False
                        if hasattr(srv, "engine_workers") and isinstance(srv.engine_workers.get("local"), dict):
                            srv.engine_workers["local"]["running"] = False
                            for _k in ("filename", "output_filename", "started_at"):
                                srv.engine_workers["local"][_k] = None
                    if code == 0:
                        try:
                            try:
                                from . import server_workers as sw
                                from . import server_engines as se
                            except ImportError:
                                try:
                                    from work.ui import server_workers as sw, server_engines as se
                                except ImportError:
                                    import server_workers as sw
                                    import server_engines as se
                            if not sw.is_scene_chunk_chain_in_progress(proj_dir, out_name_r, sid):
                                srv._pending_stitch_trigger = f"{out_name_r}.mp4"
                                se._schedule_stitch(srv, str(cfg_file), slug)
                        except Exception:
                            pass
                    try:
                        if getattr(srv, "queue_worker_active", False):
                            try:
                                from . import server_engines as se
                            except ImportError:
                                try:
                                    from work.ui import server_engines as se
                                except ImportError:
                                    import server_engines as se
                            se.wake_enabled_engine_workers(srv, slug)
                    except Exception:
                        pass

            threading.Thread(target=_run_chunk_job, daemon=True).start()
            handler.send_json({"success": True, "scene_id": sid, "from_chunk_id": from_cid, "output_filename": out_name_r, "args": cmd_args})
            return True

        handler.send_error_json(f"Unknown chunks action '{action}'", status=HTTPStatus.NOT_FOUND)
    except FileNotFoundError as exc:
        handler.send_error_json(str(exc), status=HTTPStatus.BAD_REQUEST)
    except Exception as exc:
        handler.send_error_json(str(exc), status=HTTPStatus.BAD_REQUEST)
    return True
