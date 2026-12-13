"""Persistent single-task-at-a-time local worker manager for Studio UI queue."""

from __future__ import annotations

import json
import subprocess
import threading
import uuid
from pathlib import Path

JOB_DONE_PREFIX = "[LOCAL_WORKER_JOB_DONE]"


def _se():
    try:
        from work.ui import server_engines as se
        return se
    except ImportError:
        import server_engines as se
        return se


def _sw():
    try:
        from work.ui import server_workers as sw
        return sw
    except ImportError:
        import server_workers as sw
        return sw


def _sld():
    try:
        from work.ui import server_local_daemon as sld
        return sld
    except ImportError:
        import server_local_daemon as sld
        return sld


def _wgp_config_mtime(srv) -> int | None:
    try:
        try:
            from pipeline.media_utils import auto_detect_wgp_root, find_local_config
        except ImportError:
            from work.pipeline.media_utils import auto_detect_wgp_root, find_local_config
        cfg = find_local_config(getattr(srv, "WORKSPACE_ROOT", None))
        wgp_root_s = (cfg or {}).get("wgp_root") or auto_detect_wgp_root()
        if wgp_root_s:
            wp = Path(str(wgp_root_s)) / "wgp_config.json"
            if wp.is_file():
                return wp.stat().st_mtime_ns
    except Exception:
        pass
    return None


class _WorkerState:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.proc: subprocess.Popen | None = None
        self.py_exec: str = ""
        self.runner_script: str = ""
        self.dummy_mode: bool = False
        self.wgp_cfg_mtime: int | None = None


def _get_state(srv) -> _WorkerState:
    st = getattr(srv, "_persistent_local_worker_state", None)
    if not isinstance(st, _WorkerState):
        st = _WorkerState()
        srv._persistent_local_worker_state = st
    return st


def shutdown_persistent_local_worker(srv, terminate_wait_s: float = 3.0) -> None:
    """Cleanly shuts down any idle/active persistent local worker process or unloads local GPU daemon VRAM."""
    if getattr(srv, "use_local_wgp_daemon", False):
        try:
            _sld().unload_local_wgp_daemon(srv)
        except Exception:
            pass
    se = _se()
    st = _get_state(srv)
    with st.lock:
        proc = st.proc
        st.proc = None
    if proc is None or proc.poll() is not None:
        return
    try:
        if proc.stdin and not proc.stdin.closed:
            proc.stdin.write(json.dumps({"op": "shutdown"}) + "\n")
            proc.stdin.flush()
            proc.stdin.close()
    except Exception:
        pass
    try:
        proc.wait(timeout=terminate_wait_s)
    except subprocess.TimeoutExpired:
        se.terminate_proc(srv, proc)
    except Exception:
        se.terminate_proc(srv, proc)
    finally:
        for stream in (proc.stdin, proc.stdout):
            if stream is not None:
                try: stream.close()
                except Exception: pass


def _spawn_worker_locked(srv, st: _WorkerState, py_exec: str, env: dict[str, str], dummy_mode: bool, cfg_mtime: int | None) -> subprocess.Popen:
    runner = str(srv.RUNNER_SCRIPT)
    proc = subprocess.Popen(
        [py_exec, "-u", runner, "--local-worker"],
        cwd=str(srv.WORKSPACE_ROOT),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=env,
    )
    st.proc = proc
    st.py_exec = py_exec
    st.runner_script = runner
    st.dummy_mode = bool(dummy_mode)
    st.wgp_cfg_mtime = cfg_mtime
    return proc


def _ensure_worker(srv, py_exec: str, env: dict[str, str]) -> subprocess.Popen:
    st = _get_state(srv)
    dummy_mode = bool(getattr(srv, "dummy_render_mode", False))
    runner = str(srv.RUNNER_SCRIPT)
    cfg_mtime = _wgp_config_mtime(srv)
    with st.lock:
        proc = st.proc
        stale = (
            proc is None
            or proc.poll() is not None
            or st.py_exec != py_exec
            or st.runner_script != runner
            or st.dummy_mode != dummy_mode
            or (cfg_mtime is not None and st.wgp_cfg_mtime is not None and st.wgp_cfg_mtime != cfg_mtime)
        )
        if not stale:
            return proc
    if proc is not None and proc.poll() is None:
        srv.broadcast_log("[Studio UI] Restarting persistent local worker (config or runtime changed)...")
        shutdown_persistent_local_worker(srv)
    with st.lock:
        srv.broadcast_log("[Studio UI] Starting persistent local Wan2GP worker...")
        return _spawn_worker_locked(srv, st, py_exec, env, dummy_mode, cfg_mtime)


def execute_local_persistent_task(
    srv,
    cmd_args: list[str],
    project_slug: str,
    slot_id: str | None = None,
    target_filename: str | None = None,
) -> int:
    """Runs a single local render job through the warm persistent Wan2GP worker process."""
    se = _se()
    sw = _sw()
    b_tag, _t_stem, py_exec, env, clean_cmd_args = sw.prepare_render_execution(
        srv, cmd_args, project_slug, engine_tag="local", slot_id=slot_id, target_filename=target_filename,
    )
    srv.broadcast_log(f"[Studio UI] Executing (warm local worker): {' '.join(cmd_args)}")
    job_id = uuid.uuid4().hex[:12]
    payload = json.dumps({"op": "run", "job_id": job_id, "cmd_args": clean_cmd_args}) + "\n"

    proc = None
    exit_code = -1
    stop_triggered = False
    recycle_worker = False
    try:
        for send_try in range(2):
            proc = _ensure_worker(srv, py_exec, env)
            try:
                assert proc.stdin is not None
                proc.stdin.write(payload)
                proc.stdin.flush()
                break
            except (BrokenPipeError, OSError):
                proc = None
                shutdown_persistent_local_worker(srv, terminate_wait_s=0.5)
                if send_try == 1:
                    raise

        assert proc is not None and proc.stdout is not None
        sw.attach_render_process(srv, proc, b_tag, slot_id)

        got_done = False
        while True:
            if sw.is_stop_triggered(srv, b_tag, slot_id):
                stop_triggered = True
                recycle_worker = True
                break
            try:
                line = proc.stdout.readline()
            except Exception as read_exc:
                srv.broadcast_log(f"[Studio UI Error] Local worker pipe read failed for {target_filename or project_slug}: {read_exc}")
                recycle_worker = True
                break
            if not line:
                recycle_worker = True
                break
            clean_line = line.rstrip("\r\n")
            if JOB_DONE_PREFIX in clean_line:
                before, _, after = clean_line.partition(JOB_DONE_PREFIX)
                if before.strip():
                    try: se.emit_process_line(srv, before.rstrip(), engine_tag=b_tag)
                    except Exception: pass
                try:
                    info = json.loads(after.strip())
                except Exception:
                    info = {}
                if not info or str(info.get("job_id") or "") in ("", job_id):
                    exit_code = int(info.get("exit_code", 0) or 0)
                    got_done = True
                    if exit_code != 0:
                        recycle_worker = True
                    break
                continue
            try:
                se.emit_process_line(srv, clean_line, engine_tag=b_tag)
            except Exception as emit_exc:
                srv.broadcast_log(f"[Studio UI Warning] Log parse error: {emit_exc}")

        if not got_done and proc is not None:
            wait_s = 3 if stop_triggered else 10
            try:
                proc.wait(timeout=wait_s)
                exit_code = int(proc.returncode if proc.returncode is not None else -1)
            except subprocess.TimeoutExpired:
                se.terminate_proc(srv, proc)
                exit_code = -9
            except Exception:
                exit_code = -9
    except Exception as exc:
        srv.broadcast_log(f"[Studio UI Error] Persistent worker error: {exc}")
        exit_code = -1
        recycle_worker = True
    finally:
        sw.finalize_render_process(srv, proc, b_tag, slot_id, exit_code)
        if recycle_worker:
            shutdown_persistent_local_worker(srv, terminate_wait_s=1.0)

    srv.broadcast_log(f"[Studio UI] Finished single render (exit code {exit_code})")
    return exit_code


def call_engine_execute(srv, sw_mod, cmd_args: list[str], slug: str, backend: str, slot_id: str | None = None, target_filename: str | None = None) -> int:
    """Dispatches slot execution through mocked overrides, persistent local worker, or one-shot subprocess."""
    fn = getattr(srv, "execute_single_render", sw_mod.execute_single_render)
    if fn is not sw_mod.execute_single_render:
        return fn(cmd_args, slug)
    if _se().norm_engine(backend) == "local" and getattr(srv, "use_local_wgp_daemon", False) and not getattr(srv, "dummy_render_mode", False):
        return fn(cmd_args, slug, engine_tag=backend, slot_id=slot_id, target_filename=target_filename)
    if _se().norm_engine(backend) == "local" and bool(getattr(srv, "use_persistent_local_worker", True)):
        return execute_local_persistent_task(srv, cmd_args, slug, slot_id=slot_id, target_filename=target_filename)
    return fn(cmd_args, slug, engine_tag=backend, slot_id=slot_id, target_filename=target_filename)
