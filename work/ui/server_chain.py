"""REST endpoints & queue helpers for intra-scene sub-chunks and inter-scene seamless chaining."""

from __future__ import annotations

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


def annotate_chain_queue_items(queue: list[dict], scene_by_id: dict[str, dict], ctx: Any = None) -> None:
    """Attaches `continue_from`, `chunk_count`, and per-chunk progress metadata to Studio queue items."""
    if not isinstance(queue, list):
        return
    rdir = getattr(ctx, "renders_dir", None)
    jdir = getattr(ctx, "jobs_dir", None)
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
            cdir = (rdir / "chunks" / sid) if rdir else None
            cstate: dict[str, Any] = {}
            if cdir and (cdir / "chunk_state.json").is_file():
                try:
                    cstate = (json.loads((cdir / "chunk_state.json").read_text(encoding="utf-8")).get("chunks") or {})
                except Exception:
                    cstate = {}
            c_prog: list[dict[str, Any]] = []
            done_n = 0
            for i, ch in enumerate(chunks, 1):
                cid = str(ch.get("id") or f"c{i:02d}")
                is_live = bool(live and live["chunk_id"].lower() == cid.lower())
                mp4_ok = bool(cdir and out_fn and (cdir / f"{out_fn}__{cid}.mp4").is_file() and (cdir / f"{out_fn}__{cid}.mp4").stat().st_size > 1000)
                if is_live:
                    c_prog.append({"id": cid, "status": "rendering", "pct": live.get("pct"), "raw_phase": live.get("raw_phase"), "step": live.get("step"), "total_steps": live.get("total_steps")})
                elif mp4_ok:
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

    cdir = ctx.renders_dir / "chunks" / sid
    cstate_file = cdir / "chunk_state.json"
    cstate: dict[str, Any] = {}
    if cstate_file.is_file():
        try:
            cstate = json.loads(cstate_file.read_text(encoding="utf-8"))
        except Exception:
            cstate = {}
    stored = cstate.get("chunks") or {}

    raw_chunks = sc.get("chunks") if isinstance(sc.get("chunks"), list) else []
    out_chunks: list[dict[str, Any]] = []
    for i, ch in enumerate(raw_chunks, 1):
        if not isinstance(ch, dict):
            continue
        cid = str(ch.get("id") or f"c{i:02d}")
        s_off = round(float(ch.get("start_offset", 0.0)), 2)
        e_off = round(float(ch.get("end_offset", 5.0)), 2)
        mp4_p = cdir / f"{out_name}__{cid}.mp4"
        strip_p = cdir / f"{out_name}__{cid}_strip.jpg"
        st_ent = stored.get(cid) or {}
        is_live = bool(live and str(live.get("chunk_id") or "").lower() == cid.lower())
        has_mp4 = (not is_live) and mp4_p.is_file() and mp4_p.stat().st_size > 1000
        ent = {
            "id": cid,
            "start_offset": s_off,
            "end_offset": e_off,
            "duration": round(max(0.1, e_off - s_off), 2),
            "prompt": str(ch.get("prompt") or ""),
            "seed": ch.get("seed"),
            "rendered": has_mp4,
            "rendering": is_live,
            "frames": int(st_ent.get("frames") or 0),
            "strip_url": f"/media/{slug}/renders/chunks/{sid}/{strip_p.name}?t={int(strip_p.stat().st_mtime)}" if strip_p.is_file() else "",
            "clip_url": f"/media/{slug}/renders/chunks/{sid}/{mp4_p.name}?t={int(mp4_p.stat().st_mtime)}" if has_mp4 else "",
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
            if hasattr(srv, "backup_project_json"):
                srv.backup_project_json(cfg_file)
            by_dur = payload.get("duration_s") is not None
            val = float(payload["duration_s"]) if by_dur else int(payload.get("count") or 4)
            sc["chunks"] = build_subdivided_chunks(sc, val, by_duration=by_dur)
            cfg_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
            try:
                srv.compute_fast_project_queue(slug, force_recheck=False)
            except Exception:
                pass
            ctx = ProjectContext(cfg_file)
            ctx_sc = next(s for s in ctx.scenes if str(s.get("id") or "").upper() == sid.upper())
            res_payload = _scene_chunks_payload(ctx, slug, ctx_sc)
            res_payload["project"] = data
            handler.send_json(res_payload)
            return True

        if action == "clear":
            if hasattr(srv, "backup_project_json"):
                srv.backup_project_json(cfg_file)
            sc.pop("chunks", None)
            cfg_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
            try:
                srv.compute_fast_project_queue(slug, force_recheck=False)
            except Exception:
                pass
            ctx = ProjectContext(cfg_file)
            ctx_sc = next(s for s in ctx.scenes if str(s.get("id") or "").upper() == sid.upper())
            res_payload = _scene_chunks_payload(ctx, slug, ctx_sc)
            res_payload["project"] = data
            handler.send_json(res_payload)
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
            cmd_args = [str(cfg_file), sid, "--skip-anchors", "--no-queue-sync"]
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
                    import server_engines as se
                except ImportError:
                    from . import server_engines as se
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
                    try:
                        if getattr(srv, "queue_worker_active", False):
                            try:
                                import server_engines as se
                            except ImportError:
                                from . import server_engines as se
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
