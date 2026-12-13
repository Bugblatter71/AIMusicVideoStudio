"""Detached Render Coordinator HTTP daemon isolating queue/GPU rendering from Web UI restarts."""

from __future__ import annotations

import argparse
import hmac
import json
import os
import secrets
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent.parent
for _p in (str(WORKSPACE_ROOT), str(WORKSPACE_ROOT / "work")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from . import process_ctl as pctl
    from . import render_actions as ract
    from . import server as _srv_mod
    from . import server_chain as schain
    from . import server_engines as seng
    from . import server_fal as sfal
    from . import server_local_daemon as sld
    from . import server_remote_wgp as srw
    from . import server_routes as sroutes
    from . import server_security as ssec
except ImportError:
    import process_ctl as pctl  # type: ignore
    import render_actions as ract  # type: ignore
    import server as _srv_mod  # type: ignore
    import server_chain as schain  # type: ignore
    import server_engines as seng  # type: ignore
    import server_fal as sfal  # type: ignore
    import server_local_daemon as sld  # type: ignore
    import server_remote_wgp as srw  # type: ignore
    import server_routes as sroutes  # type: ignore
    import server_security as ssec  # type: ignore

try:
    from pipeline.duet_roi import handle_repair_lipsync_api
    from pipeline.upscale import handle_upscale_api
except ImportError:
    from work.pipeline.duet_roi import handle_repair_lipsync_api  # type: ignore
    from work.pipeline.upscale import handle_upscale_api  # type: ignore

RENDER_DAEMON_DEFAULT_PORT = 7861


def _srv():
    return _srv_mod


def _is_busy(srv) -> bool:
    with srv.render_lock:
        if getattr(srv, "queue_worker_active", False) or getattr(srv, "stitch_in_progress", False):
            return True
        if srv.render_status.get("running"):
            return True
        if srv.active_process is not None and srv.active_process.poll() is None:
            return True
        for b in seng.ENGINES:
            if any(s.get("running") for s in (srv.engine_slots.get(b) or {}).values()):
                return True
    return False


def _make_render_handler(token: str, started_at: float, shutdown_cb):
    class RenderDaemonHandler(BaseHTTPRequestHandler):
        server_version = "StudioRenderDaemon/1.0"

        def log_message(self, format, *args):
            if os.environ.get("MVG_RENDER_DAEMON_QUIET", "1") == "1":
                return
            super().log_message(format, *args)

        def _auth_ok(self) -> bool:
            if not token:
                return True
            provided = self.headers.get("X-Render-Token")
            if provided and hmac.compare_digest(token.encode("utf-8"), str(provided).strip().encode("utf-8")):
                return True
            self.send_error_json("Unauthorized: invalid X-Render-Token", status=HTTPStatus.UNAUTHORIZED)
            return False

        def send_json(self, data: dict[str, Any], status: HTTPStatus | int = HTTPStatus.OK):
            raw = json.dumps(data).encode("utf-8")
            try:
                self.send_response(int(status))
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return

        def send_error_json(self, msg: str, status: HTTPStatus | int = HTTPStatus.BAD_REQUEST):
            self.send_json({"success": False, "error": msg}, status=status)

        def do_GET(self):
            if not self._auth_ok():
                return
            srv = _srv()
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/v1/render/health":
                self.send_json({
                    "ok": True,
                    "role": "render_daemon",
                    "pid": os.getpid(),
                    "started_at": started_at,
                    "busy": _is_busy(srv),
                    "dummy_render": bool(getattr(srv, "dummy_render_mode", False)),
                    "local_wgp": sld.get_local_wgp_daemon_status(srv) if getattr(srv, "use_local_wgp_daemon", False) else {"online": False},
                })
                return

            if path == "/v1/render/status":
                st = srv.get_multi_engine_render_status(srv)
                st["dummy_render"] = bool(getattr(srv, "dummy_render_mode", False))
                st["daemon_pid"] = os.getpid()
                st["daemon_mode"] = True
                if getattr(srv, "use_local_wgp_daemon", False):
                    st["local_wgp"] = sld.get_local_wgp_daemon_status(srv)
                self.send_json(st)
                return

            if path == "/v1/render/dummy_mode":
                self.send_json({"success": True, "dummy_render": bool(getattr(srv, "dummy_render_mode", False))})
                return

            if path in ("/v1/render/remote_status", "/v1/render/remote_config"):
                orig = "/api/remote_wgp/status" if path == "/v1/render/remote_status" else "/api/remote_wgp/config"
                srw.handle_remote_wgp_get(self, orig, parsed)
                return

            if path == "/v1/render/active_map":
                qs = parse_qs(parsed.query)
                slug = str(qs.get("slug", [""])[0] or "").strip()
                if not slug:
                    self.send_json({"active": False, "map": {}})
                    return
                is_any, amap = seng.active_rendering_map(srv, slug)
                self.send_json({"active": bool(is_any), "map": amap})
                return

            if path == "/v1/render/events":
                qs = parse_qs(parsed.query)
                since_raw = qs.get("since", [self.headers.get("Last-Event-ID") or "0"])[0]
                try:
                    since_seq = max(0, int(since_raw or 0))
                except (TypeError, ValueError):
                    since_seq = 0
                ract.stream_sse_events(self, srv, since_seq=since_seq)
                return

            self.send_error_json("Not found", status=HTTPStatus.NOT_FOUND)

        def do_POST(self):
            if not self._auth_ok():
                return
            srv = _srv()
            path = urlparse(self.path).path
            body, json_err = ssec.read_json_dict(self)
            if json_err:
                self.send_error_json(json_err, status=HTTPStatus.BAD_REQUEST)
                return
            body = body or {}

            if path == "/v1/render/start":
                ract.handle_render_start_action(self, srv, body, sroutes._require_project)
                return
            if path == "/v1/render/stop":
                ract.handle_render_stop_action(self, srv, body, sroutes._require_project)
                return
            if path == "/v1/render/engines":
                sfal.handle_fal_post(self, "/api/render/engines", body)
                return
            if path == "/v1/render/queue/set_engine":
                sfal.handle_fal_post(self, "/api/queue/set_engine", body)
                return
            if path == "/v1/render/queue/move":
                ract.handle_queue_move_action(self, srv, body, sroutes._require_project)
                return
            if path == "/v1/render/queue/reorder":
                ract.handle_queue_reorder_action(self, srv, body, sroutes._require_project)
                return
            if path == "/v1/render/queue/remove":
                ract.handle_queue_remove_action(self, srv, body, sroutes._require_project)
                return
            if path == "/v1/render/queue/enqueue":
                ract.handle_queue_enqueue_action(self, srv, body, sroutes._require_project)
                return
            if path == "/v1/render/queue/enqueue_all":
                ract.handle_queue_enqueue_all_action(self, srv, body, sroutes._require_project)
                return
            if path == "/v1/render/queue/clear":
                ract.handle_queue_clear_action(self, srv, body, sroutes._require_project)
                return
            if path == "/v1/render/queue/compute":
                slug = str(body.get("slug") or "").strip()
                if not slug or not sroutes._require_project(self, srv, slug, need_cfg=False)[0]:
                    if not slug:
                        self.send_error_json("slug is required")
                    return
                q = srv.compute_fast_project_queue(slug, force_recheck=bool(body.get("force_recheck", False)))
                if body.get("wake_if_active") and getattr(srv, "queue_worker_active", False):
                    ract.reset_session_blocks_for_items(srv, [x for x in (q or []) if x.get("status") == "queued" and x.get("needs_render")], clear_failed=False)
                    srv.wake_enabled_engine_workers(srv, slug)
                self.send_json({"success": True, "slug": slug, "queue": q})
                return
            if path == "/v1/render/stitch":
                ract.handle_stitch_action(self, srv, body, sroutes._require_project)
                return
            if path == "/v1/render/chunks":
                orig_path = str(body.get("path") or "")
                orig_body = body.get("body") if isinstance(body.get("body"), dict) else {}
                if schain.handle_chain_post(self, srv, orig_path, orig_body, sroutes._require_project):
                    return
                self.send_error_json("Unknown chunk action", status=HTTPStatus.NOT_FOUND)
                return
            if path == "/v1/render/upscale":
                handle_upscale_api(self, srv, body)
                return
            if path == "/v1/render/repair_lipsync":
                handle_repair_lipsync_api(self, srv, body)
                return
            if path == "/v1/render/dummy_mode":
                srv.dummy_render_mode = bool(body.get("enabled", True))
                srv.broadcast_log(f"[Studio UI Settings] Dummy render mode {'ENABLED' if srv.dummy_render_mode else 'DISABLED'}")
                self.send_json({"success": True, "dummy_render": bool(srv.dummy_render_mode)})
                return
            if path == "/v1/render/remote_test":
                srw.handle_remote_wgp_post(self, "/api/remote_wgp/test", body)
                return
            if path == "/v1/render/remote_config":
                srw.handle_remote_wgp_post(self, "/api/remote_wgp/config", body)
                return
            if path == "/v1/render/remote_cancel":
                res = srw.cancel_remote_and_wake(srv, url=str(body.get("url") or "").strip(), token=str(body.get("token") or "").strip())
                self.send_json({"success": bool(res.get("ok")), **res})
                return
            if path == "/v1/render/shutdown":
                force = bool(body.get("force", False))
                if not force and _is_busy(srv):
                    self.send_error_json("Render daemon is busy running jobs", status=HTTPStatus.CONFLICT)
                    return
                if bool(body.get("unload_gpu", False)) and getattr(srv, "use_local_wgp_daemon", False):
                    sld.unload_local_wgp_daemon(srv)
                self.send_json({"ok": True, "shutting_down": True})
                threading.Thread(target=shutdown_cb, daemon=True, name="render-daemon-stop").start()
                return

            self.send_error_json("Not found", status=HTTPStatus.NOT_FOUND)

    return RenderDaemonHandler


def create_render_daemon_server(
    host: str = "127.0.0.1",
    port: int = RENDER_DAEMON_DEFAULT_PORT,
    *,
    token: str = "",
    use_local_wgp_daemon: bool = True,
    dummy_mode: bool = False,
) -> tuple[ThreadingHTTPServer, str, dict[str, Any]]:
    srv = _srv()
    srv.render_daemon_url = ""
    srv.render_daemon_token = ""
    srv.use_local_wgp_daemon = bool(use_local_wgp_daemon)
    if dummy_mode:
        srv.dummy_render_mode = True
    started_at = round(time.time(), 3)
    srv._boot_started_at = started_at
    holder: dict[str, Any] = {}

    def _shutdown():
        time.sleep(0.15)
        srv_obj = holder.get("httpd")
        if srv_obj is not None:
            try:
                srv_obj.shutdown()
            except Exception:
                pass

    httpd = ThreadingHTTPServer((host, int(port)), _make_render_handler(token, started_at, _shutdown))
    httpd.daemon_threads = True
    holder["httpd"] = httpd
    info = {
        "role": "render_daemon",
        "pid": os.getpid(),
        "host": host,
        "port": int(httpd.server_address[1]),
        "url": f"http://{host}:{int(httpd.server_address[1])}",
        "token": token,
        "started_at": started_at,
    }
    return httpd, token, info


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Studio Render Coordinator Daemon")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.environ.get("MVG_RENDER_PORT", str(RENDER_DAEMON_DEFAULT_PORT))))
    parser.add_argument("--token", default=os.environ.get("MVG_RENDER_TOKEN", ""))
    parser.add_argument("--dummy", action="store_true")
    parser.add_argument("--no-local-gpu-daemon", action="store_true")
    parser.add_argument("--record-name", default=os.environ.get("MVG_RENDER_RECORD_NAME", "render_daemon"))
    args = parser.parse_args(argv)

    eff_tok = str(args.token or "").strip() or secrets.token_hex(16)
    httpd, _, info = create_render_daemon_server(
        host=args.host,
        port=args.port,
        token=eff_tok,
        use_local_wgp_daemon=not args.no_local_gpu_daemon,
        dummy_mode=bool(args.dummy),
    )
    ws = Path(getattr(_srv(), "WORKSPACE_ROOT", WORKSPACE_ROOT)).resolve()
    pctl.write_service_record(args.record_name, info, ws)
    print("=" * 72, flush=True)
    print("  AIMusicVideoStudio - Detached Render Coordinator Daemon", flush=True)
    print("=" * 72, flush=True)
    print(f"  URL       : {info['url']} (PID {info['pid']})", flush=True)
    print(f"  Local GPU : {'Detached remote_wgp_daemon (localhost)' if not args.no_local_gpu_daemon else 'In-process / legacy'}", flush=True)
    print("=" * 72, flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[RenderDaemon] Shutting down...", flush=True)
    finally:
        httpd.server_close()
        pctl.clear_service_record(args.record_name, expected_pid=os.getpid(), workspace_root=ws)


if __name__ == "__main__":
    main()
