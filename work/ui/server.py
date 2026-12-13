"""Music Video Generation Studio - Local Web UI Server.

Zero external dependencies - powered entirely by Python standard library:
- ThreadingHTTPServer for concurrent requests & SSE streaming
- HTTP 206 Partial Content (Range requests) for smooth audio & video scrubbing
- Subprocess manager with real-time log broadcast
- Automated timestamped backup on every save
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

# Module aliases
for _alias in ("server", "work.ui.server", "ui.server"):
    if _alias not in sys.modules:
        sys.modules[_alias] = sys.modules[__name__]

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent.parent
STATIC_DIR = Path(__file__).resolve().parent / "static"
PROJECTS_DIR = Path(os.environ["MVG_PROJECTS_DIR"]).resolve() if os.environ.get("MVG_PROJECTS_DIR") else (WORKSPACE_ROOT / "projects")
BACKUP_DIR = Path(os.environ["MVG_BACKUP_DIR"]).resolve() if os.environ.get("MVG_BACKUP_DIR") else (WORKSPACE_ROOT / "backup")
RUNNER_SCRIPT = WORKSPACE_ROOT / "work" / "run_overnight_v3.py"
PROFILES_FILE = WORKSPACE_ROOT / "model_profiles.json"
TEMPLATE_FILE = WORKSPACE_ROOT / "project_template.json"
TEMPLATES_FILE = TEMPLATE_FILE

for _p in (str(WORKSPACE_ROOT), str(WORKSPACE_ROOT / "work")):
    if _p not in sys.path:
        sys.path.insert(0, _p)
try:
    from run_overnight_v3 import (
        ProjectContext,
        compute_project_task_hashes,
        resolve_rendered_clip_path,
        find_local_config,
        auto_detect_wgp_root,
        is_valid_wgp_root,
        find_wgp_venv_python,
        repair_stale_local_config,
    )
except ImportError as _imp_err:
    print(f"[Studio UI Warning] Failed importing pipeline helpers in server.py: {_imp_err}", file=sys.stderr)
    ProjectContext = None
    compute_project_task_hashes = None
    resolve_rendered_clip_path = None
    find_local_config = None
    auto_detect_wgp_root = None
    is_valid_wgp_root = None
    find_wgp_venv_python = None
    repair_stale_local_config = None


def resolve_engine_python() -> str:
    """Finds the best Python interpreter for GPU rendering jobs.
    Checks each candidate path individually and re-scans Pinokio if any prior path stopped working.
    """
    for env_k in ("PINOKIO_PY", "WGP_PYTHON", "ENGINE_PYTHON"):
        env_py = os.environ.get(env_k)
        if env_py and Path(env_py).is_file():
            return str(Path(env_py).resolve())

    if find_local_config:
        try:
            cfg = find_local_config(WORKSPACE_ROOT)
            cfg_py = cfg.get("python_path") or cfg.get("python") or cfg.get("wgp_python")
            if cfg_py and Path(cfg_py).is_file():
                return str(Path(cfg_py).resolve())
            cfg_wgp = cfg.get("wgp_root") or cfg.get("environment", {}).get("wgp_root")
            if cfg_wgp and (not is_valid_wgp_root or is_valid_wgp_root(cfg_wgp)):
                cand = find_wgp_venv_python(cfg_wgp) if find_wgp_venv_python else next(
                    (Path(cfg_wgp) / r for r in ("venv/Scripts/python.exe", "venv/bin/python") if (Path(cfg_wgp) / r).is_file()), None
                )
                if cand:
                    return str(cand.resolve())
        except Exception:
            pass

    if auto_detect_wgp_root:
        try:
            detected = auto_detect_wgp_root()
            if detected:
                cand = find_wgp_venv_python(detected) if find_wgp_venv_python else next(
                    (detected / r for r in ("venv/Scripts/python.exe", "venv/bin/python") if (detected / r).is_file()), None
                )
                if cand:
                    return str(cand.resolve())
        except Exception:
            pass

    return sys.executable


# Global state for background render subprocess
render_lock = threading.RLock()
active_process: subprocess.Popen | None = None
log_subscribers: list[threading.Event] = []
log_seq_counter = 0
log_history: list[tuple[int, str]] = []
log_seq_slugs: dict[int, str | None] = {}
render_status = {
    "running": False,
    "exit_code": None,
    "current_project": None,
    "args": [],
    "start_time": None,
}
render_job_queue: list[tuple[list[str], str]] = []
queue_worker_active = False
queue_worker_thread = None
current_worker_id = 0
stitch_progress = None
stitch_pending = False
last_backup_times: dict[str, float] = {}
dummy_render_mode: bool = bool(os.environ.get("DUMMY_RENDER", "0") in ("1", "true", "yes"))
enabled_engines: dict[str, bool] = {"local": True, "remote_wgp": False, "fal": False, "minimax": False}
max_parallel: dict[str, int] = {"local": 1, "remote_wgp": 1, "fal": 1, "minimax": 1}
engine_slots: dict[str, dict] = {b: {} for b in ("local", "remote_wgp", "fal", "minimax")}
engine_workers: dict[str, dict] = {
    b: {"running": False, "draining": False, "active_process": None, "active_count": 0, "max_parallel": 1, "filename": None, "output_filename": None, "scene_id": None, "target_arg": None, "started_at": None, "worker_id": 0, "stop_requested": False, "project": None}
    for b in ("local", "remote_wgp", "fal", "minimax")
}
queue_file_lock = threading.RLock()
local_adhoc_busy = False
render_daemon_url: str = ""
render_daemon_token: str = ""
use_local_wgp_daemon: bool = False
ui_server_port: int = 7860
_ui_restart_requested: bool = False
_ui_shutdown_cb = None
_remote_compute_queue_fn = None


def broadcast_log(line: str, project_slug: str | None = None):
    global log_seq_counter
    with render_lock:
        log_seq_counter += 1
        eff_slug = project_slug
        if not eff_slug:
            for prefix in ("[MASTER_STITCH_START]", "[QUEUE_ACTIVE]", "[QUEUE_DONE]", "[QUEUE_FAIL]", "[QUEUE_CANCEL]", "[QUEUE_SKIP]", "[QUEUE_PROGRESS]"):
                if line.startswith(prefix):
                    try:
                        eff_slug = json.loads(line[len(prefix):].strip()).get("slug") or eff_slug
                    except Exception:
                        pass
                    break
            if not eff_slug and (render_status.get("running") or queue_worker_active or any(w.get("running") for w in engine_workers.values())):
                eff_slug = render_status.get("current_project")
        log_history.append((log_seq_counter, line))
        log_seq_slugs[log_seq_counter] = eff_slug
        if len(log_history) > 3000:
            old_seq, _ = log_history.pop(0)
            log_seq_slugs.pop(old_seq, None)


try:
    from pipeline.project_paths import resolve_project_dirs
except ImportError:
    try:
        from work.pipeline.project_paths import resolve_project_dirs
    except ImportError:
        resolve_project_dirs = None


def read_project_engine_status(slug: str | None) -> dict | None:
    """Reads the live structured Wan2GP engine_status.json for a project if present."""
    if not slug:
        return None
    proj_dir = PROJECTS_DIR / slug
    jdir = resolve_project_dirs(proj_dir)["jobs"] if resolve_project_dirs else (proj_dir / "work" / "jobs")
    st_file = jdir / "engine_status.json"
    if st_file.is_file():
        try:
            data = json.loads(st_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return None


# Submodule re-exports
try:
    from work.ui.server_workers import (
        derive_scene_id,
        derive_target_arg,
        execute_single_render,
        kill_active_render,
        run_anchor_worker,
        run_pipeline_worker,
        run_queue_worker,
        run_stitch_worker,
        stitch_in_progress,
        stitch_lock,
    )
    from work.ui.server_queue import (
        backup_project_json,
        clear_project_queue,
        collect_project_clips,
        compute_fast_project_queue,
        delete_scene_in_project_data,
        derive_duplicate_scene_id,
        derive_split_scene_ids,
        duplicate_scene_in_project_data,
        duplicate_scene_with_takes,
        enqueue_in_project_queue,
        extract_anchor_id,
        is_scene_match,
        move_in_project_queue,
        reorder_in_project_queue,
        normalize_queue_units,
        prepare_targeted_queue_items,
        remove_from_project_queue,
        resolve_project_resolution,
        split_scene_in_project_data,
    )
    from work.ui.server_routes import (
        StudioRequestHandler,
        run_server,
    )
    from work.ui.server_engines import (
        get_multi_engine_render_status,
        kill_engine_render,
        run_multi_engine_queue_worker,
        set_enabled_engines,
        set_queue_item_backend_override,
        wake_enabled_engine_workers,
    )
    from work.ui.server_queue_history import get_done_queue_history, record_done_items
except ImportError:
    from server_workers import (
        derive_scene_id,
        derive_target_arg,
        execute_single_render,
        kill_active_render,
        run_anchor_worker,
        run_pipeline_worker,
        run_queue_worker,
        run_stitch_worker,
        stitch_in_progress,
        stitch_lock,
    )
    from server_queue import (
        backup_project_json,
        clear_project_queue,
        collect_project_clips,
        compute_fast_project_queue,
        delete_scene_in_project_data,
        derive_duplicate_scene_id,
        derive_split_scene_ids,
        duplicate_scene_in_project_data,
        duplicate_scene_with_takes,
        enqueue_in_project_queue,
        extract_anchor_id,
        is_scene_match,
        move_in_project_queue,
        reorder_in_project_queue,
        normalize_queue_units,
        prepare_targeted_queue_items,
        remove_from_project_queue,
        resolve_project_resolution,
        split_scene_in_project_data,
    )
    from server_routes import (
        StudioRequestHandler,
        run_server,
    )
    from server_engines import (
        get_multi_engine_render_status,
        kill_engine_render,
        run_multi_engine_queue_worker,
        set_enabled_engines,
        set_queue_item_backend_override,
        wake_enabled_engine_workers,
    )
    from server_queue_history import get_done_queue_history, record_done_items

__all__ = [
    "WORKSPACE_ROOT",
    "STATIC_DIR",
    "PROJECTS_DIR",
    "BACKUP_DIR",
    "RUNNER_SCRIPT",
    "PROFILES_FILE",
    "TEMPLATE_FILE",
    "TEMPLATES_FILE",
    "ProjectContext",
    "compute_project_task_hashes",
    "resolve_rendered_clip_path",
    "find_local_config",
    "auto_detect_wgp_root",
    "resolve_engine_python",
    "render_lock",
    "active_process",
    "log_subscribers",
    "log_seq_counter",
    "log_history",
    "render_status",
    "render_job_queue",
    "queue_worker_active",
    "queue_worker_thread",
    "current_worker_id",
    "last_backup_times",
    "dummy_render_mode",
    "broadcast_log",
    "read_project_engine_status",
    "derive_scene_id",
    "derive_target_arg",
    "kill_active_render",
    "execute_single_render",
    "run_anchor_worker",
    "run_stitch_worker",
    "stitch_lock",
    "stitch_in_progress",
    "run_pipeline_worker",
    "run_queue_worker",
    "extract_anchor_id",
    "backup_project_json",
    "resolve_project_resolution",
    "collect_project_clips",
    "compute_fast_project_queue",
    "derive_split_scene_ids",
    "derive_duplicate_scene_id",
    "split_scene_in_project_data",
    "delete_scene_in_project_data",
    "duplicate_scene_in_project_data",
    "duplicate_scene_with_takes",
    "is_scene_match",
    "move_in_project_queue",
    "reorder_in_project_queue",
    "normalize_queue_units",
    "remove_from_project_queue",
    "enqueue_in_project_queue",
    "clear_project_queue",
    "prepare_targeted_queue_items",
    "get_done_queue_history",
    "record_done_items",
    "StudioRequestHandler",
    "run_server",
]


if __name__ == "__main__":
    _boot_started_at = time.time()
    if repair_stale_local_config:
        try:
            repair_stale_local_config(WORKSPACE_ROOT)
        except Exception:
            pass
    port = 7860
    render_port = 7861
    argv_tail = sys.argv[1:]
    open_browser = "--open-browser" in argv_tail
    no_render_daemon = "--no-render-daemon" in argv_tail
    for i, a in enumerate(argv_tail):
        if a in ("--port", "-p") and i + 1 < len(argv_tail):
            port = int(argv_tail[i + 1])
        elif a == "--render-port" and i + 1 < len(argv_tail):
            render_port = int(argv_tail[i + 1])
    if "--dummy" in argv_tail:
        dummy_render_mode = True
    if not no_render_daemon:
        try:
            from work.ui import render_client
        except ImportError:
            import render_client
        try:
            render_client.ensure_render_daemon_running(sys.modules[__name__], port=render_port)
        except Exception as _rd_exc:
            print(f"[Studio UI Warning] Detached Render Daemon unavailable ({_rd_exc}); using in-process mode.", file=sys.stderr)
    run_server(port, open_browser=open_browser)
    if _ui_restart_requested and os.environ.get("MVG_UI_WRAPPER") == "1":
        sys.exit(42)
