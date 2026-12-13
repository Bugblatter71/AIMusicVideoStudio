"""Cross-platform detached service registry, HTTP probing, and safe PID lifecycle helpers."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent.parent


def runtime_dir(workspace_root: Path | None = None) -> Path:
    env_r = os.environ.get("MVG_RUNTIME_DIR", "").strip()
    rdir = Path(env_r).resolve() if env_r else (Path(workspace_root or WORKSPACE_ROOT).resolve() / ".runtime")
    rdir.mkdir(parents=True, exist_ok=True)
    return rdir


def service_record_path(name: str, workspace_root: Path | None = None) -> Path:
    clean = "".join(c if (c.isalnum() or c in "._-") else "_" for c in str(name or "svc"))
    return runtime_dir(workspace_root) / f"{clean}.json"


def read_service_record(name: str, workspace_root: Path | None = None) -> dict[str, Any] | None:
    p = service_record_path(name, workspace_root)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def write_service_record(name: str, payload: dict[str, Any], workspace_root: Path | None = None) -> Path:
    p = service_record_path(name, workspace_root)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f".{p.name}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(str(tmp), str(p))
    return p


def clear_service_record(name: str, *, expected_pid: int | None = None, workspace_root: Path | None = None) -> None:
    p = service_record_path(name, workspace_root)
    if not p.is_file():
        return
    if expected_pid is not None:
        cur = read_service_record(name, workspace_root)
        if cur and int(cur.get("pid") or 0) != int(expected_pid):
            return
    try:
        p.unlink()
    except OSError:
        pass


def is_pid_alive(pid: int | None) -> bool:
    try:
        pid_i = int(pid or 0)
    except (TypeError, ValueError):
        return False
    if pid_i <= 0:
        return False
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.windll.kernel32
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid_i)
            if not h:
                return False
            try:
                code = wintypes.DWORD()
                if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                    return False
                return int(code.value) == STILL_ACTIVE
            finally:
                k32.CloseHandle(h)
        except Exception:
            pass
    try:
        os.kill(pid_i, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def terminate_pid_tree(pid: int | None, timeout_s: float = 3.0) -> None:
    try:
        pid_i = int(pid or 0)
    except (TypeError, ValueError):
        return
    if pid_i <= 0 or pid_i == os.getpid():
        return
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid_i)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=max(1.0, float(timeout_s)),
                check=False,
            )
            return
        except Exception:
            pass
    try:
        import signal
        os.kill(pid_i, signal.SIGTERM)
        dl = time.time() + max(0.2, float(timeout_s))
        while time.time() < dl and is_pid_alive(pid_i):
            time.sleep(0.05)
        if is_pid_alive(pid_i) and hasattr(signal, "SIGKILL"):
            os.kill(pid_i, signal.SIGKILL)
    except Exception:
        pass


def _rotate_log_if_large(log_path: Path, max_bytes: int = 2 * 1024 * 1024) -> None:
    try:
        if log_path.is_file() and log_path.stat().st_size > max_bytes:
            prev = log_path.with_suffix(".prev.log")
            if prev.exists():
                prev.unlink()
            os.replace(str(log_path), str(prev))
    except OSError:
        pass


def spawn_detached_python(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    log_path: Path,
) -> subprocess.Popen:
    """Starts a background Python daemon completely detached from parent console/signals."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    _rotate_log_if_large(log_path)
    spawn_env = dict(env or {})
    spawn_env.setdefault("FOR_DISABLE_CONSOLE_CTRL_HANDLER", "1")
    popen_kw: dict[str, Any] = {
        "cwd": str(cwd),
        "stdin": subprocess.DEVNULL,
        "stderr": subprocess.STDOUT,
        "env": spawn_env,
        "close_fds": True,
    }
    if sys.platform == "win32":
        # Avoid combining DETACHED_PROCESS with CREATE_NO_WINDOW (conflicting Win32 flags).
        # CREATE_NO_WINDOW + CREATE_NEW_PROCESS_GROUP isolates daemons from parent console close events.
        cnw = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
        cpg = int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        flags = (cnw | cpg) if cnw else (int(getattr(subprocess, "DETACHED_PROCESS", 0)) | cpg)
        if flags:
            popen_kw["creationflags"] = flags
    else:
        popen_kw["start_new_session"] = True

    with open(log_path, "ab") as log_fh:
        popen_kw["stdout"] = log_fh
        return subprocess.Popen(cmd, **popen_kw)


def http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout_s: float = 3.0,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    hdrs: dict[str, str] = {"User-Agent": "AIMusicVideoStudio-ProcessCtl/1.0"}
    if payload is not None:
        hdrs["Content-Type"] = "application/json; charset=utf-8"
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=float(timeout_s)) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw) if raw.strip() else {}
            return int(getattr(resp, "status", 200)), (parsed if isinstance(parsed, dict) else {"data": parsed})
    except urllib.error.HTTPError as exc:
        raw_err = ""
        try:
            raw_err = (exc.read() or b"").decode("utf-8", errors="replace")
            parsed_err = json.loads(raw_err) if raw_err.strip().startswith("{") else {"error": raw_err or exc.reason}
        except Exception:
            parsed_err = {"error": raw_err or str(exc.reason)}
        return int(exc.code), (parsed_err if isinstance(parsed_err, dict) else {"error": str(parsed_err)})


def wait_for_health(
    health_url: str,
    *,
    headers: dict[str, str] | None = None,
    proc: subprocess.Popen | None = None,
    timeout_s: float = 12.0,
) -> dict[str, Any] | None:
    dl = time.time() + max(0.5, float(timeout_s))
    probe_to = max(2.5, min(4.0, float(timeout_s) / 3.0))
    while time.time() < dl:
        if proc is not None and proc.poll() is not None:
            return None
        try:
            rem = max(0.5, dl - time.time())
            code, body = http_json(health_url, headers=headers, timeout_s=min(probe_to, rem))
            if code == 200 and body.get("ok"):
                return body
        except Exception:
            pass
        time.sleep(0.15)
    return None


def restart_only_ui_server(*, port: int = 7860, workspace_root: Path | None = None, open_browser: bool = False) -> bool:
    """Restarts ONLY the Web UI server (:7860) cleanly without touching Render or Local GPU daemons."""
    ws = Path(workspace_root or WORKSPACE_ROOT).resolve()
    ui_url = f"http://127.0.0.1:{int(port)}"
    old_pid = None
    try:
        c_h, h_d = http_json(f"{ui_url}/api/system/health", timeout_s=1.2)
        if c_h == 200:
            old_pid = (h_d.get("ui_server") or {}).get("pid")
    except Exception:
        pass
    rec = read_service_record("ui_server", ws)
    if not old_pid and isinstance(rec, dict) and int(rec.get("port") or 0) == int(port):
        old_pid = rec.get("pid")

    triggered_http = False
    try:
        code, res = http_json(f"{ui_url}/api/system/restart_ui", method="POST", payload={}, timeout_s=3.0)
        if code == 200 and res.get("restarting"):
            triggered_http = True
    except Exception:
        pass

    if not triggered_http:
        if old_pid and is_pid_alive(old_pid):
            terminate_pid_tree(old_pid, timeout_s=3.0)
            clear_service_record("ui_server", expected_pid=old_pid, workspace_root=ws)
        ui_script = ws / "work" / "ui" / "server.py"
        env = os.environ.copy()
        if not open_browser:
            env["MVG_NO_BROWSER"] = "1"
        cmd = [sys.executable, "-u", str(ui_script), "--port", str(int(port))]
        if open_browser:
            cmd.append("--open-browser")
        spawn_detached_python(cmd, cwd=ws, env=env, log_path=runtime_dir(ws) / "ui_server.log")

    dl = time.time() + 12.0
    while time.time() < dl:
        try:
            c2, d2 = http_json(f"{ui_url}/api/system/health", timeout_s=1.0)
            new_pid = (d2.get("ui_server") or {}).get("pid")
            if c2 == 200 and d2.get("success") and (old_pid is None or new_pid != old_pid):
                rd = d2.get("render_daemon") or {}
                print(
                    f"[OK] UI Server running at {ui_url} (PID {new_pid}); "
                    f"Render Daemon {'online PID ' + str(rd.get('pid')) if rd.get('online') else 'standby'}.",
                    flush=True,
                )
                return True
        except Exception:
            pass
        time.sleep(0.25)
    print(f"[WARN] Timed out waiting for UI Server restart at {ui_url}.", file=sys.stderr, flush=True)
    return False


def stop_detached_daemons(*, force: bool = False, workspace_root: Path | None = None) -> None:
    ws = Path(workspace_root or WORKSPACE_ROOT).resolve()
    for name in ("ui_server", "render_daemon", "local_wgp_daemon"):
        rec = read_service_record(name, ws)
        if not rec:
            continue
        pid = rec.get("pid")
        if name == "render_daemon" and not force and rec.get("url"):
            try:
                tok = str(rec.get("token") or "")
                code, _ = http_json(
                    f"{str(rec['url']).rstrip('/')}/v1/render/shutdown",
                    method="POST",
                    payload={"force": False},
                    headers={"X-Render-Token": tok} if tok else {},
                    timeout_s=2.0,
                )
                if code == 409:
                    print("[WARN] Render daemon is busy; pass --force to terminate active renders.", file=sys.stderr)
                    continue
            except Exception:
                pass
        if pid and is_pid_alive(pid):
            terminate_pid_tree(pid, timeout_s=3.0)
        clear_service_record(name, expected_pid=pid, workspace_root=ws)


def main(argv: list[str] | None = None) -> int:
    import argparse
    p = argparse.ArgumentParser(description="Studio detached process controller")
    sub = p.add_subparsers(dest="cmd", required=True)
    p_ru = sub.add_parser("restart-ui", help="Restart ONLY the UI Web Server without disturbing active renders")
    p_ru.add_argument("--port", type=int, default=7860)
    p_ru.add_argument("--open-browser", action="store_true")
    p_stop = sub.add_parser("stop-all", help="Stop detached UI/Render/GPU daemons")
    p_stop.add_argument("--force", action="store_true")
    args = p.parse_args(argv)
    if args.cmd == "restart-ui":
        return 0 if restart_only_ui_server(port=args.port, open_browser=bool(args.open_browser)) else 1
    if args.cmd == "stop-all":
        stop_detached_daemons(force=bool(args.force))
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
