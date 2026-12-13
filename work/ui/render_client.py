"""Client proxy & lifecycle manager connecting the thin UI Server (:7860) to the Render Daemon (:7861)."""

from __future__ import annotations

import http.client
import json
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
from http import HTTPStatus
from pathlib import Path
from typing import Any

try:
    from . import process_ctl as pctl
    from . import server_engine_io as seio
except ImportError:
    import process_ctl as pctl  # type: ignore
    import server_engine_io as seio  # type: ignore

RENDER_DAEMON_DEFAULT_PORT = 7861
_LOCK = threading.RLock()


def is_enabled(srv) -> bool:
    return bool(str(getattr(srv, "render_daemon_url", "") or "").strip())


def bind_server(srv, url: str, token: str = "") -> None:
    srv.render_daemon_url = str(url or "").strip().rstrip("/")
    srv.render_daemon_token = str(token or "").strip()
    srv._remote_compute_queue_fn = compute_queue


def compute_queue(srv, slug: str, *, force_recheck: bool = False, wake_if_active: bool = False) -> list[dict]:
    code, data = _req(
        srv,
        "/v1/render/queue/compute",
        method="POST",
        payload={"slug": slug, "force_recheck": bool(force_recheck), "wake_if_active": bool(wake_if_active)},
        timeout_s=15.0,
    )
    if code != 200:
        raise RuntimeError(data.get("error") or f"HTTP {code}")
    q = data.get("queue")
    return q if isinstance(q, list) else []


def _headers(srv) -> dict[str, str]:
    tok = str(getattr(srv, "render_daemon_token", "") or "").strip()
    return {"X-Render-Token": tok} if tok else {}


def _req(srv, path: str, *, method: str = "GET", payload: dict | None = None, timeout_s: float = 15.0) -> tuple[int, dict[str, Any]]:
    base = str(getattr(srv, "render_daemon_url", "") or "").strip().rstrip("/")
    if not base:
        raise RuntimeError("Render daemon URL is not configured")
    return pctl.http_json(f"{base}{path}", method=method, payload=payload, headers=_headers(srv), timeout_s=timeout_s)


def ensure_render_daemon_running(srv, *, port: int = RENDER_DAEMON_DEFAULT_PORT) -> tuple[str, str]:
    """Ensures detached `render_daemon.py` is alive on loopback and binds srv proxy credentials."""
    ws = Path(getattr(srv, "WORKSPACE_ROOT", pctl.WORKSPACE_ROOT)).resolve()
    env_url = os.environ.get("MVG_RENDER_URL", "").strip().rstrip("/")
    env_tok = os.environ.get("MVG_RENDER_TOKEN", "").strip()
    if env_url:
        try:
            code, h = pctl.http_json(f"{env_url}/v1/render/health", headers={"X-Render-Token": env_tok} if env_tok else {}, timeout_s=1.2)
            if code == 200 and h.get("ok"):
                srv.render_daemon_url = env_url
                srv.render_daemon_token = env_tok
                bind_server(srv, env_url, env_tok)
                return env_url, env_tok
        except Exception:
            pass

    with _LOCK:
        rec = pctl.read_service_record("render_daemon", ws)
        if isinstance(rec, dict) and rec.get("url"):
            rpid = rec.get("pid")
            if rpid and not pctl.is_pid_alive(rpid):
                pctl.clear_service_record("render_daemon", expected_pid=rpid, workspace_root=ws)
            else:
                try:
                    tok = str(rec.get("token") or "")
                    code, h = pctl.http_json(f"{str(rec['url']).rstrip('/')}/v1/render/health", headers={"X-Render-Token": tok} if tok else {}, timeout_s=2.0)
                    if code == 200 and h.get("ok"):
                        srv.render_daemon_url = str(rec["url"]).rstrip("/")
                        srv.render_daemon_token = tok
                        bind_server(srv, srv.render_daemon_url, tok)
                        return srv.render_daemon_url, tok
                except Exception:
                    pass

        eff_port = int(os.environ.get("MVG_RENDER_PORT", str(port)) or port)
        try:
            from . import server_local_daemon as sld
            eff_port = sld._pick_loopback_port("127.0.0.1", eff_port, allow_fallback=(not os.environ.get("MVG_RENDER_PORT")))
        except Exception:
            pass
        url = f"http://127.0.0.1:{eff_port}"
        tok = secrets.token_hex(16)
        daemon_script = ws / "work" / "ui" / "render_daemon.py"
        if not daemon_script.is_file():
            raise FileNotFoundError(f"Missing render daemon script: {daemon_script}")
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8:replace"
        env["MVG_RENDER_PORT"] = str(eff_port)
        env["MVG_RENDER_TOKEN"] = tok
        cmd = [sys.executable, "-u", str(daemon_script), "--host", "127.0.0.1", "--port", str(eff_port), "--token", tok]
        if getattr(srv, "dummy_render_mode", False):
            cmd.append("--dummy")
        log_path = pctl.runtime_dir(ws) / "render_daemon.log"
        proc = pctl.spawn_detached_python(cmd, cwd=ws, env=env, log_path=log_path)
        h = pctl.wait_for_health(f"{url}/v1/render/health", headers={"X-Render-Token": tok}, proc=proc, timeout_s=15.0)
        if h is None:
            pctl.terminate_pid_tree(proc.pid, timeout_s=2.0)
            raise RuntimeError(f"Render daemon failed to start on {url} (check {log_path})")
        srv.render_daemon_url = url
        srv.render_daemon_token = tok
        bind_server(srv, url, tok)
        print(f"[Studio UI] Connected to detached Render Daemon at {url} (PID {h.get('pid') or proc.pid}).", flush=True)
        return url, tok


def _send_upstream_result(handler, code: int, data: dict[str, Any]) -> None:
    if hasattr(handler, "send_json"):
        try:
            handler.send_json(data, status=HTTPStatus(code))
            return
        except TypeError:
            pass
    raw = json.dumps(data).encode("utf-8")
    handler.send_response(int(code))
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(raw)))
    handler.end_headers()
    handler.wfile.write(raw)


def _send_daemon_unavailable(handler, exc: Exception) -> None:
    _send_upstream_result(handler, HTTPStatus.SERVICE_UNAVAILABLE, {"success": False, "error": f"Render daemon unreachable: {exc}"})


def get_status(srv) -> dict[str, Any]:
    code, data = _req(srv, "/v1/render/status", timeout_s=5.0)
    if code != 200:
        raise RuntimeError(data.get("error") or f"HTTP {code}")
    return data


def get_active_rendering_map(srv, slug: str) -> tuple[bool, dict[str, dict]] | None:
    if not is_enabled(srv) or not slug:
        return None
    try:
        q = urllib.parse.urlencode({"slug": slug})
        code, data = _req(srv, f"/v1/render/active_map?{q}", timeout_s=3.0)
        if code == 200 and isinstance(data.get("map"), dict):
            return bool(data.get("active")), data["map"]
    except Exception:
        pass
    return None


def is_local_gpu_busy(srv) -> bool | None:
    if not is_enabled(srv):
        return None
    try:
        st = get_status(srv)
        loc = ((st.get("engines") or {}).get("local") or {})
        if loc.get("running") or int(loc.get("active_count") or 0) > 0:
            return True
        lw = st.get("local_wgp") or {}
        return bool((lw.get("health") or {}).get("busy"))
    except Exception:
        return None


def _proxy_sse(handler, srv) -> None:
    base = str(getattr(srv, "render_daemon_url", "") or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(base)
    cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    hdrs = _headers(srv)
    last_id = (handler.headers.get("Last-Event-ID") or "").strip()
    if last_id:
        hdrs["Last-Event-ID"] = last_id
    target_q = f"?since={urllib.parse.quote(last_id)}" if last_id else ""

    try:
        conn = cls(parsed.hostname, port, timeout=30.0)
        conn.request("GET", f"/v1/render/events{target_q}", headers=hdrs)
        resp = conn.getresponse()
        if resp.status != 200:
            conn.close()
            _send_daemon_unavailable(handler, RuntimeError(f"SSE HTTP {resp.status}"))
            return
    except Exception as exc:
        _send_daemon_unavailable(handler, exc)
        return

    handler.send_response(HTTPStatus.OK)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
    handler.send_header("Connection", "keep-alive")
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.end_headers()
    try:
        while True:
            chunk = resp.fp.readline() if hasattr(resp, "fp") and resp.fp else resp.readline()
            if not chunk:
                break
            handler.wfile.write(chunk)
            if chunk in (b"\n", b"\r\n"):
                handler.wfile.flush()
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _system_status_payload(srv) -> dict[str, Any]:
    rd_status = {"online": False}
    if is_enabled(srv):
        try:
            _, h = _req(srv, "/v1/render/health", timeout_s=1.5)
            rd_status = {"online": bool(h.get("ok")), **h}
        except Exception as exc:
            rd_status = {"online": False, "url": srv.render_daemon_url, "error": str(exc)}
    return {
        "ok": True,
        "success": True,
        "ui_server": {
            "pid": os.getpid(),
            "port": int(getattr(srv, "ui_server_port", 7860) or 7860),
            "wrapper_managed": os.environ.get("MVG_UI_WRAPPER") == "1",
            "render_daemon_proxy": is_enabled(srv),
        },
        "render_daemon": rd_status,
    }


def spawn_ui_replacement(srv) -> None:
    """Spawns a detached replacement UI Server after the old listening socket has closed cleanly."""
    ws = Path(getattr(srv, "WORKSPACE_ROOT", pctl.WORKSPACE_ROOT)).resolve()
    port = int(getattr(srv, "ui_server_port", 7860) or 7860)
    ui_script = ws / "work" / "ui" / "server.py"
    env = os.environ.copy()
    env["MVG_NO_BROWSER"] = "1"
    cmd = [sys.executable, "-u", str(ui_script), "--port", str(port)]
    if getattr(srv, "dummy_render_mode", False):
        cmd.append("--dummy")
    if not is_enabled(srv):
        cmd.append("--no-render-daemon")
    pctl.spawn_detached_python(cmd, cwd=ws, env=env, log_path=pctl.runtime_dir(ws) / "ui_server_restart.log")


def _trigger_ui_restart(srv) -> dict[str, Any]:
    port = int(getattr(srv, "ui_server_port", 7860) or 7860)
    shutdown_cb = getattr(srv, "_ui_shutdown_cb", None)

    def _restart_worker():
        time.sleep(0.2)
        srv._ui_restart_requested = True
        if callable(shutdown_cb):
            try:
                shutdown_cb()
            except Exception:
                pass

    threading.Thread(target=_restart_worker, daemon=True, name="ui-server-restart").start()
    return {"success": True, "restarting": True, "port": port, "render_daemon_preserved": is_enabled(srv)}


def maybe_handle_get(handler, srv, path: str) -> bool:
    if path in ("/api/system/health", "/api/system/info", "/api/system/daemon_status"):
        _send_upstream_result(handler, HTTPStatus.OK, _system_status_payload(srv))
        return True
    if not is_enabled(srv):
        return False
    if path == "/api/render/status":
        try:
            _send_upstream_result(handler, HTTPStatus.OK, get_status(srv))
        except Exception as exc:
            _send_daemon_unavailable(handler, exc)
        return True
    if path == "/api/render/events":
        _proxy_sse(handler, srv)
        return True
    if path == "/api/settings/dummy_mode":
        try:
            code, data = _req(srv, "/v1/render/dummy_mode", timeout_s=3.0)
            _send_upstream_result(handler, code, data)
        except Exception as exc:
            _send_daemon_unavailable(handler, exc)
        return True
    if path in ("/api/remote_wgp/status", "/api/remote_wgp/config"):
        try:
            q = f"?{urllib.parse.urlparse(handler.path).query}" if urllib.parse.urlparse(handler.path).query else ""
            sub = "/v1/render/remote_status" if path == "/api/remote_wgp/status" else "/v1/render/remote_config"
            code, data = _req(srv, f"{sub}{q}", timeout_s=4.0)
            _send_upstream_result(handler, code, data)
            return True
        except Exception:
            return False
    return False


_POST_PROXY_MAP = {
    "/api/render/start": "/v1/render/start",
    "/api/render/stop": "/v1/render/stop",
    "/api/render/engines": "/v1/render/engines",
    "/api/queue/set_engine": "/v1/render/queue/set_engine",
    "/api/queue/move": "/v1/render/queue/move",
    "/api/queue/reorder": "/v1/render/queue/reorder",
    "/api/queue/remove": "/v1/render/queue/remove",
    "/api/queue/enqueue": "/v1/render/queue/enqueue",
    "/api/queue/enqueue_all": "/v1/render/queue/enqueue_all",
    "/api/queue/clear": "/v1/render/queue/clear",
    "/api/stitch": "/v1/render/stitch",
    "/api/takes/upscale": "/v1/render/upscale",
    "/api/takes/repair_lipsync": "/v1/render/repair_lipsync",
    "/api/settings/dummy_mode": "/v1/render/dummy_mode",
    "/api/remote_wgp/test": "/v1/render/remote_test",
    "/api/remote_wgp/config": "/v1/render/remote_config",
    "/api/remote_wgp/cancel": "/v1/render/remote_cancel",
}


def maybe_handle_post(handler, srv, path: str, body: dict | None) -> bool:
    if path == "/api/system/restart_ui":
        _send_upstream_result(handler, HTTPStatus.OK, _trigger_ui_restart(srv))
        return True
    if not is_enabled(srv):
        return False
    target = _POST_PROXY_MAP.get(path)
    if target is None and path.startswith("/api/project/") and path.rstrip("/").endswith("/chunks/render"):
        target = "/v1/render/chunks"
        payload = {"path": path, "body": body or {}}
    elif target is not None:
        payload = body or {}
    else:
        return False

    try:
        code, data = _req(srv, target, method="POST", payload=payload, timeout_s=30.0)
        if path == "/api/settings/dummy_mode" and code == 200 and "dummy_render" in data:
            srv.dummy_render_mode = bool(data["dummy_render"])
        _send_upstream_result(handler, code, data)
    except Exception as exc:
        _send_daemon_unavailable(handler, exc)
    return True
