"""Shared render execution handlers and SSE streamer used by Studio UI fallback and Render Daemon."""

from __future__ import annotations

import json
import threading
import time
from http import HTTPStatus
from pathlib import Path

try:
    from pipeline.project_paths import resolve_queue_file
except ImportError:
    try:
        from work.pipeline.project_paths import resolve_queue_file
    except ImportError:
        resolve_queue_file = None

try:
    from .server_engine_io import ENGINES, count_eligible_items, parse_valid_engine, requeue_failed_items, reset_session_blocks_for_items
    from .server_security import resolve_config_in_project_safe
except ImportError:
    from server_engine_io import ENGINES, count_eligible_items, parse_valid_engine, requeue_failed_items, reset_session_blocks_for_items  # type: ignore
    from server_security import resolve_config_in_project_safe  # type: ignore

_SSE_STICKY_TOKENS = (
    "[ANCHORS_UPDATED]", "[MASTER_UPDATED]", "[MASTER_LOCKED]", "[MASTER_ERROR]",
    "[MASTER_STITCH_", "[UPSCALE_DONE]", "[REPAIR_LIPSYNC_DONE]",
    "[CRITIQUE_UPDATED]", "[CRITIQUE_VLM_START]", "[AGENT_WAKE_STATE]",
)
_SSE_QUEUE_TOKENS = ("[QUEUE_ACTIVE]", "[QUEUE_PROGRESS]", "[QUEUE_DONE]", "[QUEUE_FAIL]", "[QUEUE_CANCEL]", "[QUEUE_SKIP]")


def handle_queue_move_action(handler, srv, body: dict | None, require_project) -> None:
    slug, item_id, direction = (body or {}).get("slug"), (body or {}).get("id"), (body or {}).get("direction", "up")
    if not slug or not item_id:
        handler.send_error_json("slug and id are required")
        return
    if not require_project(handler, srv, slug, need_cfg=False)[0]:
        return
    try:
        q = srv.move_in_project_queue(slug, item_id, direction)
        handler.send_json({"success": True, "slug": slug, "queue": q, "done_queue": srv.get_done_queue_history(srv, slug, q)})
    except Exception as e:
        handler.send_error_json(str(e))


def handle_queue_reorder_action(handler, srv, body: dict | None, require_project) -> None:
    slug, item_id, target_id = (body or {}).get("slug"), (body or {}).get("id") or (body or {}).get("item_id"), (body or {}).get("target_id")
    position, order = (body or {}).get("position", "before"), (body or {}).get("order")
    if not slug or (not order and (not item_id or not target_id)):
        handler.send_error_json("slug and (order or (id and target_id)) are required")
        return
    if not require_project(handler, srv, slug, need_cfg=False)[0]:
        return
    try:
        q = srv.reorder_in_project_queue(slug, item_id=item_id, target_id=target_id, position=position, order=order)
        handler.send_json({"success": True, "slug": slug, "queue": q, "done_queue": srv.get_done_queue_history(srv, slug, q)})
    except Exception as e:
        handler.send_error_json(str(e))


def handle_queue_remove_action(handler, srv, body: dict | None, require_project) -> None:
    slug, item_id = (body or {}).get("slug"), (body or {}).get("id")
    if not slug or not item_id:
        handler.send_error_json("slug and id are required")
        return
    if not require_project(handler, srv, slug, need_cfg=False)[0]:
        return
    try:
        q = srv.remove_from_project_queue(slug, item_id)
        handler.send_json({"success": True, "slug": slug, "queue": q, "done_queue": srv.get_done_queue_history(srv, slug, q)})
    except Exception as e:
        handler.send_error_json(str(e))


def handle_queue_enqueue_action(handler, srv, body: dict | None, require_project) -> None:
    slug, item_id = (body or {}).get("slug"), (body or {}).get("id")
    if not slug or not item_id:
        handler.send_error_json("slug and id are required")
        return
    if not require_project(handler, srv, slug, need_cfg=False)[0]:
        return
    try:
        items = srv.enqueue_in_project_queue(slug, item_id)
        srv.run_queue_worker(slug, force_restart=False)
        handler.send_json({"success": True, "slug": slug, "queue": items, "done_queue": srv.get_done_queue_history(srv, slug, items)})
    except RuntimeError as e:
        handler.send_error_json(str(e), status=HTTPStatus.CONFLICT)
    except Exception as e:
        handler.send_error_json(str(e))


def handle_queue_enqueue_all_action(handler, srv, body: dict | None, require_project) -> None:
    slug = (body or {}).get("slug")
    if not slug:
        handler.send_error_json("slug is required")
        return
    p_dir, _ = require_project(handler, srv, slug, need_cfg=False)
    if not p_dir:
        return
    c_f = resolve_config_in_project_safe(p_dir)
    if c_f and getattr(srv, "ProjectContext", None):
        try:
            try:
                from pipeline.stage1_anchors import collect_missing_scene_anchors
                from pipeline.anchor_takes import prepare_targeted_anchor_queue_items
            except ImportError:
                from work.pipeline.stage1_anchors import collect_missing_scene_anchors
                from work.pipeline.anchor_takes import prepare_targeted_anchor_queue_items
            miss_a = collect_missing_scene_anchors(srv.ProjectContext(c_f))
            if miss_a:
                prepare_targeted_anchor_queue_items(srv, slug, miss_a, is_worker_running=True, auto_activate=True)
        except Exception:
            pass
    queue = srv.compute_fast_project_queue(slug, force_recheck=True)
    reset_session_blocks_for_items(srv, [x for x in (queue or []) if x.get("status") == "queued" and x.get("needs_render")], clear_failed=True)
    try:
        srv.run_queue_worker(slug, force_restart=False)
    except RuntimeError as e:
        handler.send_error_json(str(e), status=HTTPStatus.CONFLICT)
        return
    handler.send_json({"success": True, "slug": slug, "queue": queue, "done_queue": srv.get_done_queue_history(srv, slug, queue)})


def handle_queue_clear_action(handler, srv, body: dict | None, require_project) -> None:
    slug = (body or {}).get("slug")
    if not slug:
        handler.send_error_json("slug is required")
        return
    if not require_project(handler, srv, slug, need_cfg=False)[0]:
        return
    try:
        q = srv.clear_project_queue(slug)
        handler.send_json({"success": True, "slug": slug, "queue": q, "done_queue": srv.get_done_queue_history(srv, slug, q)})
    except Exception as e:
        handler.send_error_json(str(e))


def handle_stitch_action(handler, srv, body: dict | None, require_project) -> None:
    slug = (body or {}).get("slug")
    if not slug:
        handler.send_error_json("Project slug is required")
        return
    proj_dir, cfg_file = require_project(handler, srv, slug)
    if not proj_dir:
        return
    srv._pending_stitch_trigger = "manual restitch"
    threading.Thread(target=srv.run_stitch_worker, args=(str(cfg_file), slug), daemon=True).start()
    handler.send_json({"success": True, "message": "Master video restitching started immediately."})


def handle_render_start_action(handler, srv, body: dict | None, require_project) -> None:
    slug, args = (body or {}).get("slug"), (body or {}).get("args", [])
    if not slug:
        handler.send_error_json("Project slug is required")
        return
    proj_dir, config_file = require_project(handler, srv, slug)
    if not proj_dir:
        return
    if args == ["stitch"]:
        threading.Thread(target=srv.run_stitch_worker, args=(str(config_file), slug), daemon=True).start()
        handler.send_json({"success": True, "queued": False, "args": args})
        return
    is_anchor_req = bool(args and any(str(a).strip().lower() in ("--anchors-only", "anchors-only", "anchors") for a in args))
    queue_file = resolve_queue_file(proj_dir, for_write=True) if resolve_queue_file else (proj_dir / "work" / "jobs" / "v3_queue.json")
    if not queue_file.is_file():
        srv.compute_fast_project_queue(slug)
    raw_en, raw_mp = (body or {}).get("enabled_engines"), (body or {}).get("max_parallel")
    enabled_map = max_par_map = None
    if raw_en is not None:
        if not isinstance(raw_en, dict):
            handler.send_error_json("enabled_engines must be an object")
            return
        enabled_map = {}
        for k, v in raw_en.items():
            bk = parse_valid_engine(str(k))
            if bk is None:
                handler.send_error_json(f"Unsupported engine '{k}'")
                return
            enabled_map[bk] = bool(v)
    if raw_mp is not None:
        if not isinstance(raw_mp, dict):
            handler.send_error_json("max_parallel must be an object")
            return
        max_par_map = {}
        for k, v in raw_mp.items():
            bk = parse_valid_engine(str(k))
            if bk is None:
                handler.send_error_json(f"Unsupported engine '{k}'")
                return
            max_par_map[bk] = v
    if isinstance(enabled_map, dict):
        with srv.render_lock:
            for b, v in enabled_map.items():
                srv.enabled_engines[b] = v
    with srv.render_lock:
        if (getattr(srv, "queue_worker_active", False) or (srv.active_process is not None and srv.active_process.poll() is None)) and srv.render_status.get("current_project") not in (None, slug):
            handler.send_error_json(f"Another project ('{srv.render_status.get('current_project')}') is already rendering", status=HTTPStatus.CONFLICT)
            return
    if is_anchor_req:
        try:
            from pipeline.anchor_takes import prepare_targeted_anchor_queue_items
        except ImportError:
            from work.pipeline.anchor_takes import prepare_targeted_anchor_queue_items
        queued_ancs = prepare_targeted_anchor_queue_items(srv, slug, list(args))
        if not queued_ancs:
            handler.send_json({"success": True, "queued": False, "args": args, "message": "All requested anchors are already up-to-date."})
            return
    elif args:
        target_sid = str(args[0]).strip().upper()
        try:
            srv.prepare_targeted_queue_items(slug, target_sid)
        except Exception as e:
            srv.broadcast_log(f"[Studio UI Error] Failed preparing queue for scene {target_sid}: {e}")
    else:
        try:
            requeue_failed_items(srv, slug, enabled_map)
            items = srv.compute_fast_project_queue(slug, force_recheck=False)
            eff_en = enabled_map if isinstance(enabled_map, dict) else srv.enabled_engines
            queued_now = [x for x in items if x.get("status") == "queued" and x.get("needs_render")]
            if not any(eff_en.get(eb, eb == "local") and count_eligible_items(items, eb, srv) > 0 for eb in ENGINES):
                srv.broadcast_log("[Studio UI Queue] No pending passes for selected engines.")
                handler.send_json({"success": True, "queued": False, "message": "No pending passes for selected engines."})
                return
            reset_session_blocks_for_items(srv, queued_now, clear_failed=True)
        except Exception as e:
            srv.broadcast_log(f"[Studio UI Error] Failed preparing render queue: {e}")
    try:
        if enabled_map is not None or max_par_map is not None:
            srv.run_queue_worker(slug, force_restart=False, enabled_engines=enabled_map, max_parallel=max_par_map)
        else:
            srv.run_queue_worker(slug, force_restart=False)
    except RuntimeError as e:
        handler.send_error_json(str(e), status=HTTPStatus.CONFLICT)
        return
    handler.send_json({"success": True, "queued": True, "message": f"Queue running (target: {args or 'all pending'})."})


def handle_render_stop_action(handler, srv, body: dict | None, require_project) -> None:
    stop_slug = (body or {}).get("slug") if isinstance(body, dict) else None
    stop_b = (body or {}).get("backend") if isinstance(body, dict) else None
    stop_fn = (body or {}).get("filename") if isinstance(body, dict) else None
    if stop_slug and not require_project(handler, srv, str(stop_slug), need_cfg=False)[0]:
        return
    parsed_b = None
    if stop_b is not None and str(stop_b).strip():
        parsed_b = parse_valid_engine(str(stop_b))
        if parsed_b is None:
            handler.send_error_json(f"Unsupported engine '{stop_b}'")
            return
    if parsed_b or stop_fn:
        srv.kill_active_render(target_slug=stop_slug, backend=parsed_b, filename=stop_fn)
    else:
        srv.kill_active_render(target_slug=stop_slug)
    handler.send_json({"success": True, "stopped": True})


def stream_sse_events(handler, srv, since_seq: int = 0) -> None:
    handler.send_response(HTTPStatus.OK)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
    handler.send_header("Connection", "keep-alive")
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.end_headers()

    with srv.render_lock:
        existing = list(srv.log_history)
        seq_slugs = dict(getattr(srv, "log_seq_slugs", {}))
        run_floor = int(getattr(srv, "_run_log_seq_floor", 0) or 0)
        is_running = srv.render_status["running"] or getattr(srv, "queue_worker_active", False)
        exit_code = srv.render_status["exit_code"]
        max_seq = existing[-1][0] if existing else 0

    last_seen_seq = max(0, int(since_seq or 0))
    if last_seen_seq > max_seq:
        last_seen_seq = 0
    is_resume = last_seen_seq > 0

    for seq, line in existing:
        if seq <= last_seen_seq:
            continue
        last_seen_seq = seq
        if not is_resume and (
            (seq <= run_floor and any(tok in line for tok in _SSE_QUEUE_TOKENS))
            or any(tok in line for tok in _SSE_STICKY_TOKENS)
        ):
            continue
        ev_slug = seq_slugs.get(seq)
        payload = json.dumps({"text": line, "done": False, **({"slug": ev_slug} if ev_slug else {})})
        handler.wfile.write(f"id: {seq}\ndata: {payload}\n\n".encode("utf-8"))
    handler.wfile.flush()

    has_sent_done = not is_running and exit_code is not None
    ping_timer = 0.0
    while True:
        try:
            time.sleep(0.15)
            ping_timer += 0.15
            with srv.render_lock:
                is_running = srv.render_status["running"] or getattr(srv, "queue_worker_active", False)
                exit_code = srv.render_status["exit_code"]
                if srv.log_history and srv.log_history[-1][0] < last_seen_seq:
                    last_seen_seq = 0
                new_items = [(s, l, getattr(srv, "log_seq_slugs", {}).get(s)) for s, l in srv.log_history if s > last_seen_seq]

            if new_items:
                for seq, line, ev_slug in new_items:
                    payload = json.dumps({"text": line, "done": False, **({"slug": ev_slug} if ev_slug else {})})
                    handler.wfile.write(f"id: {seq}\ndata: {payload}\n\n".encode("utf-8"))
                    last_seen_seq = seq
                handler.wfile.flush()

            if is_running:
                has_sent_done = False
            elif exit_code is not None and not has_sent_done:
                has_sent_done = True
                payload = json.dumps({
                    "text": f"[Status] Process stopped (Exit code {exit_code})",
                    "done": True,
                    "exit_code": exit_code,
                })
                handler.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                handler.wfile.flush()

            if ping_timer >= 15.0:
                ping_timer = 0.0
                handler.wfile.write(b": ping\n\n")
                handler.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            break
