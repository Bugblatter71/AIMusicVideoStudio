"""Manages PC 1's detached loopback `remote_wgp_daemon.py` host for warm Local GPU rendering."""

from __future__ import annotations

import os
import secrets
import sys
import threading
import time
from pathlib import Path
from typing import Any

try:
    from . import process_ctl as pctl
except ImportError:
    import process_ctl as pctl  # type: ignore

LOCAL_WGP_DEFAULT_PORT = 7864
_DAEMON_LOCK = threading.RLock()


def _sw():
    try:
        from work.ui import server_workers as sw
        return sw
    except ImportError:
        import server_workers as sw  # type: ignore
        return sw


def _slw():
    try:
        from work.ui import server_local_worker as slw
        return slw
    except ImportError:
        import server_local_worker as slw  # type: ignore
        return slw


def _ws_root(srv) -> Path:
    return Path(getattr(srv, "WORKSPACE_ROOT", pctl.WORKSPACE_ROOT)).resolve()


def _detect_wgp_root(srv) -> str:
    try:
        try:
            from pipeline.media_utils import auto_detect_wgp_root, find_local_config
        except ImportError:
            from work.pipeline.media_utils import auto_detect_wgp_root, find_local_config
        cfg = find_local_config(_ws_root(srv))
        wgp = (cfg or {}).get("wgp_root") or (cfg or {}).get("environment", {}).get("wgp_root") or auto_detect_wgp_root()
        if wgp and Path(str(wgp)).is_dir():
            return str(Path(str(wgp)).resolve())
    except Exception:
        pass
    return ""


def _base_headers(token: str) -> dict[str, str]:
    return {"X-Worker-Token": token} if token else {}


def probe_local_wgp_daemon(url: str, token: str = "", timeout_s: float = 1.2) -> dict[str, Any] | None:
    if not url:
        return None
    try:
        code, data = pctl.http_json(f"{url.rstrip('/')}/v1/health", headers=_base_headers(token), timeout_s=timeout_s)
        if code == 200 and data.get("ok"):
            return data
    except Exception:
        pass
    return None


def _pick_loopback_port(host: str, preferred_port: int, allow_fallback: bool = True) -> int:
    import socket
    candidates = [preferred_port] + ([0] if allow_fallback else [])
    for idx, cand in enumerate(candidates):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.bind((host, cand))
                return int(sock.getsockname()[1])
        except OSError:
            if idx == len(candidates) - 1:
                return preferred_port
    return preferred_port


def _get_live_record(srv) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    ws = _ws_root(srv)
    rec = getattr(srv, "_local_wgp_daemon_rec", None)
    if isinstance(rec, dict) and rec.get("url"):
        rpid = rec.get("pid")
        if rpid and not pctl.is_pid_alive(rpid):
            srv._local_wgp_daemon_rec = None
        else:
            h = probe_local_wgp_daemon(str(rec["url"]), str(rec.get("token") or ""), timeout_s=1.0)
            if h is not None:
                return rec, h
    disk_rec = pctl.read_service_record("local_wgp_daemon", ws)
    if isinstance(disk_rec, dict) and disk_rec.get("url"):
        dpid = disk_rec.get("pid")
        if dpid and not pctl.is_pid_alive(dpid):
            pctl.clear_service_record("local_wgp_daemon", expected_pid=dpid, workspace_root=ws)
            return None, None
        h = probe_local_wgp_daemon(str(disk_rec["url"]), str(disk_rec.get("token") or ""), timeout_s=1.0)
        if h is not None:
            srv._local_wgp_daemon_rec = disk_rec
            return disk_rec, h
    return None, None


def get_local_wgp_daemon_status(srv) -> dict[str, Any]:
    """Returns non-secret health status of PC 1's detached Local GPU daemon."""
    ws = _ws_root(srv)
    env_url = os.environ.get("LOCAL_WGP_URL", "").strip().rstrip("/")
    env_tok = os.environ.get("LOCAL_WGP_TOKEN", "").strip()
    if env_url:
        h = probe_local_wgp_daemon(env_url, env_tok, timeout_s=1.0)
        return {"online": bool(h), "url": env_url, "managed": False, "health": h}
    rec, h = _get_live_record(srv)
    if rec and h:
        return {"online": True, "url": rec.get("url"), "pid": h.get("pid") or rec.get("pid"), "managed": True, "health": h}
    disk = pctl.read_service_record("local_wgp_daemon", ws)
    return {"online": False, "url": (disk or {}).get("url") or f"http://127.0.0.1:{LOCAL_WGP_DEFAULT_PORT}", "managed": True, "health": None}


def ensure_local_wgp_daemon(srv, *, force_restart: bool = False) -> dict[str, str] | None:
    """Ensures PC 1's detached `remote_wgp_daemon.py` GPU host is alive cleanly on loopback."""
    if getattr(srv, "dummy_render_mode", False):
        return None
    env_url = os.environ.get("LOCAL_WGP_URL", "").strip().rstrip("/")
    env_tok = os.environ.get("LOCAL_WGP_TOKEN", "").strip()
    if env_url and not force_restart:
        if probe_local_wgp_daemon(env_url, env_tok, timeout_s=1.5) is not None:
            return {"url": env_url, "token": env_tok}

    ws = _ws_root(srv)
    cfg_mtime = _slw()._wgp_config_mtime(srv)
    with _DAEMON_LOCK:
        rec, health = _get_live_record(srv)
        if rec and health and not force_restart:
            old_mtime = rec.get("wgp_cfg_mtime")
            if cfg_mtime is not None and old_mtime is not None and int(cfg_mtime) != int(old_mtime) and not health.get("busy"):
                try:
                    code, _ = pctl.http_json(
                        f"{rec['url'].rstrip('/')}/v1/unload",
                        method="POST",
                        payload={},
                        headers=_base_headers(str(rec.get("token") or "")),
                        timeout_s=10.0,
                    )
                    if code == 200:
                        rec["wgp_cfg_mtime"] = cfg_mtime
                        pctl.write_service_record("local_wgp_daemon", rec, ws)
                except Exception:
                    pass
            return {"url": str(rec["url"]), "token": str(rec.get("token") or "")}

        if force_restart and rec and health:
            if not health.get("busy"):
                pctl.terminate_pid_tree(rec.get("pid"), timeout_s=3.0)
                pctl.clear_service_record("local_wgp_daemon", expected_pid=rec.get("pid"), workspace_root=ws)
                srv._local_wgp_daemon_rec = None

        explicit_port = int(getattr(srv, "local_wgp_port", 0) or os.environ.get("LOCAL_WGP_PORT") or 0)
        port = explicit_port if explicit_port > 0 else _pick_loopback_port("127.0.0.1", LOCAL_WGP_DEFAULT_PORT, allow_fallback=True)
        host = "127.0.0.1"
        url = f"http://{host}:{port}"
        tok = secrets.token_hex(16)
        py_exec = srv.resolve_engine_python() if hasattr(srv, "resolve_engine_python") else sys.executable
        daemon_script = ws / "work" / "remote_wgp_daemon.py"
        if not daemon_script.is_file():
            raise FileNotFoundError(f"Missing daemon script: {daemon_script}")
        cache_dir = pctl.runtime_dir(ws) / "local_wgp_cache"
        env = _sw()._subprocess_env()
        env["REMOTE_WGP_HOST"] = host
        env["REMOTE_WGP_PORT"] = str(port)
        env["REMOTE_WGP_TOKEN"] = tok
        env["REMOTE_WGP_CACHE_DIR"] = str(cache_dir)
        env["REMOTE_WGP_QUIET"] = "1"
        wgp_root = _detect_wgp_root(srv)
        if wgp_root:
            env["WGP_ROOT"] = wgp_root

        cmd = [
            py_exec, "-u", str(daemon_script),
            "--host", host, "--port", str(port),
            "--allow-local-paths",
            "--token", tok,
            "--cache-dir", str(cache_dir),
        ]
        if wgp_root:
            cmd.extend(["--wgp-root", wgp_root])

        srv.broadcast_log(f"[Studio UI] Starting detached Local GPU daemon on {url}...")
        log_path = pctl.runtime_dir(ws) / "local_wgp_daemon.log"
        proc = pctl.spawn_detached_python(cmd, cwd=ws, env=env, log_path=log_path)
        h = pctl.wait_for_health(f"{url}/v1/health", headers=_base_headers(tok), proc=proc, timeout_s=15.0)
        if h is None:
            pctl.terminate_pid_tree(proc.pid, timeout_s=2.0)
            raise RuntimeError(f"Local GPU daemon failed to start on {url} (check {log_path})")
        new_rec = {
            "role": "local_wgp_daemon",
            "pid": int(h.get("pid") or proc.pid),
            "host": host,
            "port": port,
            "url": url,
            "token": tok,
            "wgp_cfg_mtime": cfg_mtime,
            "started_at": round(time.time(), 3),
        }
        srv._local_wgp_daemon_rec = new_rec
        pctl.write_service_record("local_wgp_daemon", new_rec, ws)
        srv.broadcast_log(f"[Studio UI] Local GPU daemon ready (PID {new_rec['pid']}, {url}).")
        return {"url": url, "token": tok}


def unload_local_wgp_daemon(srv, timeout_s: float = 10.0) -> bool:
    """Releases Wan2GP VRAM cleanly inside the detached Local GPU daemon when idle."""
    with _DAEMON_LOCK:
        rec, health = _get_live_record(srv)
        if not rec or not health:
            return False
        if health.get("busy") or not health.get("loaded_model"):
            return False
        try:
            code, _ = pctl.http_json(
                f"{rec['url'].rstrip('/')}/v1/unload",
                method="POST",
                payload={},
                headers=_base_headers(str(rec.get("token") or "")),
                timeout_s=timeout_s,
            )
            return code == 200
        except Exception:
            return False


def restart_local_wgp_daemon(srv) -> bool:
    """Cleanly recycles PC 1's Local GPU daemon process when idle (e.g. after CUDA OOM)."""
    with _DAEMON_LOCK:
        rec, health = _get_live_record(srv)
        if rec and health and health.get("busy"):
            return False
        if rec and rec.get("pid"):
            pctl.terminate_pid_tree(rec.get("pid"), timeout_s=3.0)
            pctl.clear_service_record("local_wgp_daemon", expected_pid=rec.get("pid"), workspace_root=_ws_root(srv))
        srv._local_wgp_daemon_rec = None
        if not getattr(srv, "dummy_render_mode", False):
            ensure_local_wgp_daemon(srv, force_restart=True)
        return True


def cancel_active_local_daemon_job(srv) -> bool:
    """Cancels any running Wan2GP job inside PC 1's Local GPU daemon immediately."""
    rec, health = _get_live_record(srv)
    if not rec or not health:
        return False
    jid = str(health.get("active_job_id") or "").strip()
    if not jid:
        return False
    try:
        code, _ = pctl.http_json(
            f"{rec['url'].rstrip('/')}/v1/jobs/{jid}/cancel",
            method="POST",
            payload={},
            headers=_base_headers(str(rec.get("token") or "")),
            timeout_s=3.0,
        )
        return code == 200
    except Exception:
        return False
