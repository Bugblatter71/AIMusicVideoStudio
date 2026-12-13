"""Standalone LAN HTTP worker daemon exposing a persistent local Wan2GP GPU session.

Zero external dependencies (Python stdlib only). Intended to run inside PC 2's
existing Pinokio Wan2GP Python environment so it shares PyTorch/CUDA/Wan2GP and
uses PC 2's own wgp_config.json memory profile.

Usage:
    python -u work/remote_wgp_daemon.py --port 7865 --token <shared-secret>
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import shutil
import socket
import sys
import threading
import time
import traceback
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

try:
    from . import remote_wgp_helpers as _rw_help
except ImportError:
    import remote_wgp_helpers as _rw_help  # type: ignore

ASSET_PREFIX = "asset://"
_OOM_MARKERS = ("out of memory", "outofmemoryerror", "cudaerrormemoryallocation", "allocation on device")
_PATH_SINGLE_KEYS = (
    "image_start", "image_end", "audio_guide", "audio_guide2",
    "video_guide", "video_mask", "video_source", "image_guide", "image_mask",
)
_DAEMON_FILE = Path(__file__).resolve()
_WORKER_ROOT = _DAEMON_FILE.parent.parent if _DAEMON_FILE.parent.name == "work" else _DAEMON_FILE.parent
_PATH_LIST_KEYS = ("image_refs", "video_refs")
_safe_sha256_token = _rw_help.safe_sha256_token
_file_sha256_full = _rw_help.file_sha256_full


def _safe_ext(raw: str) -> str:
    s = str(raw or "").strip().lower()
    if not s:
        return ".bin"
    if not s.startswith("."):
        s = "." + s
    cleaned = "".join(c for c in s if c.isalnum() or c == ".")
    return cleaned if 2 <= len(cleaned) <= 10 else ".bin"


class DaemonState:
    """Thread-safe asset cache, lazy WanGPSession lifecycle, and single-slot job manager."""

    def __init__(
        self,
        *,
        token: str = "",
        wgp_root: Path | None = None,
        cache_dir: Path | None = None,
        cache_max_gb: float = 4.0,
        session_factory: Callable[[Path], Any] | None = None,
        allow_local_paths: bool = False,
    ):
        self.token = str(token or "")
        self.wgp_root = wgp_root
        self.allow_local_paths = bool(allow_local_paths)
        self.cache_dir = (cache_dir or (Path.cwd() / "remote_wgp_cache")).resolve()
        self.assets_dir = self.cache_dir / "assets"
        self.outputs_dir = self.cache_dir / "outputs"
        self.assets_dir.mkdir(parents=True, exist_ok=True)
        self.outputs_dir.mkdir(parents=True, exist_ok=True)
        self.cache_max_bytes = max(128 * 1024 * 1024, int(float(cache_max_gb or 4.0) * (1024 ** 3)))

        self._session_factory = session_factory
        self._session = None
        self._session_lock = threading.Lock()
        self._gpu_lock = threading.Lock()
        self._jobs_lock = threading.RLock()
        self._cond = threading.Condition(self._jobs_lock)

        self.active_job_id: str | None = None
        self.active_handle: Any = None
        self.loaded_model: str = ""
        self.jobs: dict[str, dict[str, Any]] = {}
        self.hostname = socket.gethostname()
        self._gpu_name = ""
        self._vram_gb = 0.0
        self._gpu_probed = False
        self._shutdown_cb: Callable[[], None] | None = None
        self._restart_requested = False
        try:
            self.daemon_sha256 = _file_sha256_full(_DAEMON_FILE) if _DAEMON_FILE.is_file() else ""
        except OSError:
            self.daemon_sha256 = ""

    def verify_token(self, provided: str | None) -> bool:
        if not self.token:
            return True
        if not provided:
            return False
        return hmac.compare_digest(self.token.encode("utf-8"), str(provided).strip().encode("utf-8"))

    def get_session(self):
        with self._session_lock:
            if self._session is not None:
                return self._session
            if self._session_factory is not None:
                self._session = self._session_factory(self.outputs_dir)
                return self._session
            if not self.wgp_root or not self.wgp_root.is_dir():
                raise RuntimeError("Wan2GP root directory not found. Pass --wgp-root or set WGP_ROOT.")
            sys.path.insert(0, str(self.wgp_root))
            os.chdir(self.wgp_root)
            from shared.api import init  # type: ignore

            self._session = init(
                root=self.wgp_root,
                config_path=self.wgp_root / "wgp_config.json",
                output_dir=self.outputs_dir,
                console_output=True,
                console_isatty=False,
            )
            return self._session

    def close(self) -> None:
        with self._session_lock:
            sess = self._session
            self._session = None
        if sess is not None:
            try:
                sess.close()
            except Exception:
                pass

    def find_asset(self, sha: str) -> Path | None:
        s = _safe_sha256_token(sha)
        if not s:
            return None
        for p in self.assets_dir.glob(f"{s}.*"):
            if p.is_file() and not p.name.endswith(".tmp"):
                try:
                    os.utime(p, None)
                except OSError:
                    pass
                return p
        return None

    def store_asset(self, sha: str, ext: str, stream, content_length: int) -> Path:
        s = _safe_sha256_token(sha)
        if not s:
            raise ValueError("Invalid asset sha256")
        clean_ext = _safe_ext(ext)
        dest = self.assets_dir / f"{s}{clean_ext}"
        tmp = self.assets_dir / f".{s}.{uuid.uuid4().hex[:8]}.tmp"
        h = hashlib.sha256()
        remaining = int(content_length)
        try:
            with open(tmp, "wb") as fh:
                while remaining > 0:
                    chunk = stream.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    fh.write(chunk)
                    h.update(chunk)
                    remaining -= len(chunk)
            if remaining != 0:
                raise IOError("Truncated asset upload stream")
            actual = h.hexdigest()
            if actual != s and not actual.startswith(s):
                raise ValueError(f"Asset checksum mismatch (expected {s}, got {actual})")
            os.replace(str(tmp), str(dest))
            self._prune_asset_cache(keep=dest)
            return dest
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def _prune_asset_cache(self, keep: Path | None = None) -> None:
        files = [p for p in self.assets_dir.iterdir() if p.is_file() and not p.name.endswith(".tmp")]
        total = sum(p.stat().st_size for p in files)
        if total <= self.cache_max_bytes:
            return
        files.sort(key=lambda p: p.stat().st_mtime)
        for p in files:
            if total <= self.cache_max_bytes:
                break
            if keep is not None and p == keep:
                continue
            try:
                sz = p.stat().st_size
                p.unlink()
                total -= sz
            except OSError:
                pass

    def _resolve_asset_uri(self, val: Any) -> Any:
        if not isinstance(val, str) or not val.startswith(ASSET_PREFIX):
            if self.allow_local_paths:
                loc = _rw_help.resolve_local_input_path(val)
                if loc:
                    return loc
            return val
        rest = val[len(ASSET_PREFIX):]
        sha_part = rest.split(".", 1)[0]
        found = self.find_asset(sha_part)
        if found is None:
            raise FileNotFoundError(f"Uploaded asset not found in daemon cache: {val}")
        return str(found.resolve())

    def hydrate_task_cfg(self, task_cfg: dict[str, Any]) -> dict[str, Any]:
        out = dict(task_cfg)
        for k in _PATH_SINGLE_KEYS:
            v = out.get(k)
            if isinstance(v, str) and (v.startswith(ASSET_PREFIX) or self.allow_local_paths):
                out[k] = self._resolve_asset_uri(v)
        for k in _PATH_LIST_KEYS:
            v = out.get(k)
            if isinstance(v, list):
                out[k] = [self._resolve_asset_uri(item) for item in v]
            elif isinstance(v, str) and (v.startswith(ASSET_PREFIX) or self.allow_local_paths):
                out[k] = self._resolve_asset_uri(v)
        return out

    def health_snapshot(self) -> dict[str, Any]:
        if not self._gpu_probed:
            self._gpu_probed = True
            self._gpu_name, self._vram_gb = _rw_help.probe_gpu_info()
        avail_models = _rw_help.collect_available_model_names(self._session)
        with self._jobs_lock:
            act_rec = self.jobs.get(self.active_job_id) if self.active_job_id else None
            return {
                "ok": True,
                "hostname": self.hostname,
                "gpu_name": self._gpu_name,
                "vram_gb": self._vram_gb,
                "busy": self.active_job_id is not None,
                "active_job_id": self.active_job_id,
                "active_job": _rw_help.summarize_active_job(act_rec),
                "loaded_model": self.loaded_model,
                "available_models": avail_models,
                "daemon_sha256": self.daemon_sha256,
                "supports_self_update": bool(self.token),
                "allow_local_paths": bool(self.allow_local_paths),
                "pid": os.getpid(),
            }

    def unload_session(self) -> dict[str, Any]:
        """Releases cached WanGPSession models/VRAM cleanly when idle without shutting down the daemon."""
        if self.active_job_id is not None or self._gpu_lock.locked():
            raise BlockingIOError("GPU is busy running a job; retry unload when idle")
        self.close()
        with self._jobs_lock:
            self.loaded_model = ""
        _rw_help.clear_cuda_cache_if_available()
        return {"ok": True, "unloaded": True}

    def request_restart(self) -> dict[str, Any]:
        """Schedules an orderly daemon restart when idle."""
        if self.active_job_id is not None or self._gpu_lock.locked():
            raise BlockingIOError("GPU is busy running a job; retry restart when idle")
        self._restart_requested = True
        will_restart = _rw_help.schedule_delayed_callback(self._shutdown_cb, delay_s=0.15, name="wgp-daemon-restart")
        return {"ok": True, "restarting": will_restart}

    def apply_self_update(
        self, payload: dict[str, Any], *, target_root: Path | None = None, restart: bool = True
    ) -> dict[str, Any]:
        """Atomically applies verified daemon/launcher file updates and optionally schedules restart."""
        if not self.token:
            raise PermissionError("Remote self-update requires REMOTE_WGP_TOKEN to be configured on PC 2")
        if self.active_job_id is not None or self._gpu_lock.locked():
            raise BlockingIOError("Remote GPU is busy running a job; retry update when idle")
        updated, new_sha, will_restart = _rw_help.stage_and_apply_update(
            payload, worker_root=_WORKER_ROOT, daemon_file=_DAEMON_FILE,
            target_root=target_root, shutdown_cb=self._shutdown_cb, restart=restart,
        )
        if new_sha:
            self.daemon_sha256 = new_sha
        if will_restart:
            self._restart_requested = True
        return {"ok": True, "updated": updated, "daemon_sha256": self.daemon_sha256, "restarting": will_restart}

    def _append_event(self, job: dict[str, Any], kind: str, data: dict[str, Any]) -> None:
        with self._cond:
            seq = int(job["next_seq"])
            job["next_seq"] = seq + 1
            job["events"].append({"seq": seq, "kind": kind, "data": data})
            if kind == "progress" and isinstance(data, dict):
                job["last_progress"] = dict(data)
            job["updated_at"] = time.time()
            self._cond.notify_all()

    def _spawn_tracked_job(
        self, job_id: str, model_type: str, work_fn: Callable[[dict[str, Any]], Any], *, update_loaded_model: bool = False, meta: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Acquires the GPU lock and runs `work_fn(job_rec)` on a tracked daemon thread with OOM & cancel handling."""
        if not self._gpu_lock.acquire(blocking=False):
            raise BlockingIOError("Remote GPU is already busy running another job")
        job_out_dir = self.outputs_dir / job_id
        job_out_dir.mkdir(parents=True, exist_ok=True)
        job_rec: dict[str, Any] = {
            "job_id": job_id, "status": "running", "model_type": model_type, "meta": dict(meta or {}),
            "events": [], "next_seq": 1, "outputs": [], "errors": [], "last_progress": None,
            "cancel_requested": False, "started_at": time.time(), "updated_at": time.time(), "out_dir": job_out_dir,
        }
        with self._cond:
            self.active_job_id, self.active_handle, self.jobs[job_id] = job_id, None, job_rec
            self._cond.notify_all()

        def _runner():
            had_oom = False
            fin_status, fin_outputs, fin_errors, set_loaded = "failed", [], [], False
            try:
                res = work_fn(job_rec)
                errs = [getattr(e, "message", str(e)) for e in (getattr(res, "errors", None) or [])]
                had_oom = any(any(m in e.lower() for m in _OOM_MARKERS) for e in errs) or any(
                    any(m in str(ev.get("data", {}).get("message", "")).lower() for m in _OOM_MARKERS)
                    for ev in job_rec["events"] if ev.get("kind") == "error"
                )
                was_cancel = bool(job_rec["cancel_requested"]) or (not getattr(res, "success", False) and any("cancel" in e.lower() for e in errs))
                saved = self._collect_outputs(job_out_dir, getattr(res, "generated_files", None)) if (getattr(res, "success", False) and not was_cancel) else []
                if was_cancel:
                    fin_status, fin_errors = "cancelled", errs or ["Cancelled by user"]
                elif getattr(res, "success", False) and saved:
                    fin_status, fin_outputs, set_loaded = "completed", saved, bool(update_loaded_model and model_type)
                else:
                    fin_errors = errs or ["Wan2GP returned no generated files"]
            except Exception as exc:
                err_txt = str(exc) or traceback.format_exc(limit=3)
                had_oom = any(m in err_txt.lower() for m in _OOM_MARKERS)
                self._append_event(job_rec, "error", {"message": err_txt})
                fin_status, fin_errors = ("cancelled" if job_rec["cancel_requested"] else "failed"), [err_txt]
            finally:
                if had_oom:
                    _rw_help.clear_cuda_cache_if_available()
                self._gpu_lock.release()
                with self._cond:
                    if self.active_job_id == job_id:
                        self.active_job_id = self.active_handle = None
                    job_rec["status"], job_rec["outputs"], job_rec["errors"] = fin_status, fin_outputs, fin_errors
                    if set_loaded:
                        self.loaded_model = model_type
                    job_rec["updated_at"] = time.time()
                    self._cond.notify_all()

        threading.Thread(target=_runner, daemon=True, name=f"wgp-{job_id}").start()
        return {"job_id": job_id, "status": "running"}

    def submit_job(self, job_id: str, task_cfg: dict[str, Any]) -> dict[str, Any]:
        hydrated = self.hydrate_task_cfg(task_cfg)
        model_type = str(hydrated.get("model_type") or "")

        def _work(job_rec: dict[str, Any]):
            self._append_event(job_rec, "progress", {
                "phase": "loading_model", "raw_phase": "Initializing Wan2GP on Remote GPU...",
                "status": "Initializing Wan2GP on Remote GPU...", "progress": 1.0,
                "current_step": None, "total_steps": None, "window_index": None, "window_count": None,
            })
            sess = self.get_session()
            handle = sess.submit_task(hydrated)
            with self._cond:
                self.active_handle = handle
                if job_rec["cancel_requested"]:
                    try: handle.cancel()
                    except Exception: pass
            ev_iter = handle.events.iter_with_heartbeats(timeout=0.25) if hasattr(handle.events, "iter_with_heartbeats") else handle.events.iter(timeout=0.25)
            for ev in ev_iter:
                if ev is None:
                    continue
                if ev.kind == "progress":
                    p = ev.data
                    self._append_event(job_rec, "progress", {
                        "phase": getattr(p, "phase", None) or "inference",
                        "raw_phase": getattr(p, "raw_phase", None) or getattr(p, "phase", None) or "inference",
                        "status": getattr(p, "status", None) or getattr(p, "raw_phase", None) or "",
                        "current_step": getattr(p, "current_step", None), "total_steps": getattr(p, "total_steps", None),
                        "window_index": getattr(p, "window_index", None), "window_count": getattr(p, "window_count", None),
                        "progress": getattr(p, "progress", None),
                    })
                elif ev.kind == "error":
                    self._append_event(job_rec, "error", {"message": getattr(ev.data, "message", str(ev.data))})
            return handle.result()

        out_fn = str(hydrated.get("output_filename") or "").strip()
        job_meta = {"output_filename": out_fn, "filename": (out_fn if out_fn.endswith((".mp4", ".jpg", ".png", ".webp")) else (f"{out_fn}.mp4" if out_fn else ""))}
        return self._spawn_tracked_job(job_id, model_type, _work, update_loaded_model=True, meta=job_meta)

    def _collect_outputs(self, job_out_dir: Path, generated_files: Any) -> list[dict[str, Any]]:
        saved: list[dict[str, Any]] = []
        for idx_o, raw_p in enumerate(generated_files or []):
            src_p = Path(str(raw_p))
            if not src_p.is_file():
                continue
            dst_p = job_out_dir / f"out_{idx_o}_{src_p.name}"
            if src_p.resolve() != dst_p.resolve():
                shutil.move(str(src_p), str(dst_p))
            saved.append({
                "index": idx_o, "filename": src_p.name, "path": str(dst_p),
                "size_bytes": dst_p.stat().st_size, "sha256": _file_sha256_full(dst_p),
            })
        return saved

    def submit_postprocess_job(self, video_uri: str, kwargs: dict[str, Any]) -> str:
        """Queues `sess.run_media_postprocessing` as a pollable job with busy status and OOM cleanup."""
        local_src = Path(self._resolve_asset_uri(video_uri))
        pp_kwargs = dict(kwargs)
        if isinstance(pp_kwargs.get("postprocessing_reference_images"), list):
            pp_kwargs["postprocessing_reference_images"] = [self._resolve_asset_uri(r) for r in pp_kwargs["postprocessing_reference_images"]]
        job_id = f"pp_{uuid.uuid4().hex[:10]}"

        def _work(job_rec: dict[str, Any]):
            self._append_event(job_rec, "progress", {
                "phase": "postprocessing", "raw_phase": "Postprocessing on Remote GPU...",
                "status": "Postprocessing on Remote GPU...", "progress": 10.0,
            })
            sess = self.get_session()
            if not hasattr(sess, "run_media_postprocessing"):
                raise RuntimeError("Installed Wan2GP session does not support run_media_postprocessing")
            return sess.run_media_postprocessing(str(local_src), **pp_kwargs)

        pp_fn = local_src.name
        self._spawn_tracked_job(job_id, str(pp_kwargs.get("spatial_upsampling") or "postprocess"), _work, meta={"filename": pp_fn, "output_filename": local_src.stem})
        return job_id

    def run_postprocess(self, video_uri: str, kwargs: dict[str, Any]) -> dict[str, Any]:
        job_id = self.submit_postprocess_job(video_uri, kwargs)
        with self._cond:
            job = self.jobs[job_id]
            while job["status"] == "running":
                self._cond.wait(timeout=0.5)
            return {
                "success": job["status"] == "completed",
                "job_id": job_id,
                "output_count": len(job["outputs"]),
                "errors": list(job["errors"]),
            }

    def poll_job(self, job_id: str, since: int = 0, wait_s: float = 0.0, include_paths: bool = False) -> dict[str, Any] | None:
        deadline = time.time() + max(0.0, min(10.0, float(wait_s or 0.0)))
        with self._cond:
            job = self.jobs.get(job_id)
            if job is None:
                return None
            while job["status"] == "running" and not any(e["seq"] > since for e in job["events"]):
                rem = deadline - time.time()
                if rem <= 0:
                    break
                self._cond.wait(timeout=rem)
            evs = [e for e in job["events"] if e["seq"] > since]
            res = {
                "job_id": job_id,
                "status": job["status"],
                "loaded_model": self.loaded_model,
                "events": evs,
                "output_count": len(job["outputs"]),
                "errors": list(job["errors"]),
            }
            if include_paths and self.allow_local_paths:
                res["output_paths"] = [str(o.get("path") or "") for o in job["outputs"]]
            return res

    def cancel_job(self, job_id: str) -> bool:
        with self._cond:
            job = self.jobs.get(job_id)
            if job is None:
                return False
            job["cancel_requested"] = True
            was_running = job.get("status") == "running"
            handle = self.active_handle if self.active_job_id == job_id else None
            sess = self._session
            self._cond.notify_all()
        if was_running:
            self._append_event(job, "progress", {
                "phase": "cancelling", "raw_phase": "Cancelling on GPU (draining step)...",
                "status": "Cancelling on GPU (draining step)...",
            })
        if handle is not None:
            try:
                handle.cancel()
            except Exception:
                pass
        if sess is not None and hasattr(sess, "cancel"):
            try:
                sess.cancel()
            except Exception:
                pass
        return True

    def cancel_active_job(self) -> str | None:
        with self._cond:
            jid = self.active_job_id
        if jid and self.cancel_job(jid):
            return jid
        return None

    def get_output_meta(self, job_id: str, idx: int) -> dict[str, Any] | None:
        with self._jobs_lock:
            job = self.jobs.get(job_id)
            if not job or idx < 0 or idx >= len(job["outputs"]):
                return None
            return dict(job["outputs"][idx])

    def cleanup_job(self, job_id: str) -> bool:
        with self._jobs_lock:
            if self.active_job_id == job_id:
                return False
            job = self.jobs.pop(job_id, None)
        if job is None:
            return False
        out_dir = job.get("out_dir")
        if isinstance(out_dir, Path) and out_dir.is_dir():
            shutil.rmtree(out_dir, ignore_errors=True)
        return True


def _make_handler(state: DaemonState):
    class RemoteWgpDaemonHandler(BaseHTTPRequestHandler):
        server_version = "RemoteWgpDaemon/1.0"

        def log_message(self, format, *args):
            if os.environ.get("REMOTE_WGP_QUIET") == "1":
                return
            super().log_message(format, *args)

        def _auth_ok(self) -> bool:
            if state.verify_token(self.headers.get("X-Worker-Token")):
                return True
            self._send_json({"error": "Unauthorized: invalid X-Worker-Token"}, HTTPStatus.UNAUTHORIZED)
            return False

        def _send_json(self, data: dict[str, Any], status: HTTPStatus = HTTPStatus.OK) -> None:
            raw = json.dumps(data).encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return

        def _read_json(self) -> dict[str, Any]:
            n = int(self.headers.get("Content-Length") or "0")
            if n <= 0:
                return {}
            raw = self.rfile.read(n).decode("utf-8", errors="replace")
            obj = json.loads(raw)
            if not isinstance(obj, dict):
                raise ValueError("JSON object expected")
            return obj

        def do_HEAD(self):
            if not self._auth_ok():
                return
            path = urlparse(self.path).path
            if path.startswith("/v1/assets/"):
                sha = unquote(path[len("/v1/assets/"):].strip("/"))
                found = state.find_asset(sha)
                if found is not None:
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Length", str(found.stat().st_size))
                    self.end_headers()
                    return
                self.send_response(HTTPStatus.NOT_FOUND)
                self.end_headers()
                return
            self.send_response(HTTPStatus.NOT_FOUND)
            self.end_headers()

        def do_PUT(self):
            if not self._auth_ok():
                return
            parsed = urlparse(self.path)
            path = parsed.path
            if path.startswith("/v1/assets/"):
                sha = unquote(path[len("/v1/assets/"):].strip("/"))
                ext = parse_qs(parsed.query).get("ext", [".bin"])[0]
                clen = int(self.headers.get("Content-Length") or "-1")
                if clen < 0:
                    self._send_json({"error": "Content-Length required"}, HTTPStatus.LENGTH_REQUIRED)
                    return
                try:
                    dest = state.store_asset(sha, ext, self.rfile, clen)
                    self._send_json({"ok": True, "sha256": sha, "filename": dest.name, "size_bytes": dest.stat().st_size})
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
                return
            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

        def do_GET(self):
            if not self._auth_ok():
                return
            parsed = urlparse(self.path)
            path = parsed.path
            if path == "/v1/health":
                self._send_json(state.health_snapshot())
                return
            if path.startswith("/v1/jobs/"):
                rest = path[len("/v1/jobs/"):].strip("/").split("/")
                job_id = unquote(rest[0])
                if len(rest) == 1:
                    qs = parse_qs(parsed.query)
                    since = int(qs.get("since", ["0"])[0] or "0")
                    wait_s = float(qs.get("wait", ["0"])[0] or "0")
                    inc_paths = qs.get("include_paths", ["0"])[0] in ("1", "true", "yes")
                    snap = state.poll_job(job_id, since=since, wait_s=wait_s, include_paths=inc_paths)
                    if snap is None:
                        self._send_json({"error": "Job not found"}, HTTPStatus.NOT_FOUND)
                        return
                    self._send_json(snap)
                    return
                if len(rest) == 3 and rest[1] == "output":
                    try:
                        idx = int(rest[2])
                    except ValueError:
                        self._send_json({"error": "Invalid output index"}, HTTPStatus.BAD_REQUEST)
                        return
                    meta = state.get_output_meta(job_id, idx)
                    if not meta or not Path(meta["path"]).is_file():
                        self._send_json({"error": "Output not found"}, HTTPStatus.NOT_FOUND)
                        return
                    p = Path(meta["path"])
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(p.stat().st_size))
                    self.send_header("X-File-SHA256", meta["sha256"])
                    self.send_header("X-Filename", meta["filename"])
                    self.end_headers()
                    with open(p, "rb") as fh:
                        shutil.copyfileobj(fh, self.wfile)
                    return
            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

        def do_POST(self):
            if not self._auth_ok():
                return
            path = urlparse(self.path).path
            try:
                body = self._read_json()
            except Exception as exc:
                self._send_json({"error": f"Invalid JSON: {exc}"}, HTTPStatus.BAD_REQUEST)
                return

            if path == "/v1/defaults":
                mtype = str(body.get("model_type") or "")
                try:
                    sess = state.get_session()
                    defs = sess.get_default_settings(mtype) if hasattr(sess, "get_default_settings") else {"model_type": mtype}
                    self._send_json({"ok": True, "settings": defs if isinstance(defs, dict) else {"model_type": mtype}})
                except Exception as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            if path == "/v1/jobs":
                task_cfg = body.get("task_cfg")
                if not isinstance(task_cfg, dict):
                    self._send_json({"error": "task_cfg dict required"}, HTTPStatus.BAD_REQUEST)
                    return
                job_id = str(body.get("job_id") or uuid.uuid4().hex[:12])
                try:
                    res = state.submit_job(job_id, task_cfg)
                    self._send_json(res, HTTPStatus.ACCEPTED)
                except BlockingIOError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.CONFLICT)
                except FileNotFoundError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.PRECONDITION_FAILED)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            if path == "/v1/postprocess":
                video_uri = str(body.get("video_uri") or "")
                kwargs = body.get("kwargs") if isinstance(body.get("kwargs"), dict) else {}
                if not video_uri:
                    self._send_json({"error": "video_uri required"}, HTTPStatus.BAD_REQUEST)
                    return
                try:
                    if body.get("async"):
                        job_id = state.submit_postprocess_job(video_uri, kwargs)
                        self._send_json({"ok": True, "job_id": job_id, "status": "running"}, HTTPStatus.ACCEPTED)
                    else:
                        res = state.run_postprocess(video_uri, kwargs)
                        self._send_json(res, HTTPStatus.OK if res.get("success") else HTTPStatus.INTERNAL_SERVER_ERROR)
                except BlockingIOError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.CONFLICT)
                except FileNotFoundError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.PRECONDITION_FAILED)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            if path == "/v1/jobs/cancel_active":
                jid = state.cancel_active_job()
                self._send_json({"ok": bool(jid), "cancelled_job_id": jid}, HTTPStatus.OK)
                return

            if path.startswith("/v1/jobs/") and path.endswith("/cancel"):
                job_id = unquote(path[len("/v1/jobs/"):-len("/cancel")].strip("/"))
                ok = state.cancel_job(job_id)
                self._send_json({"ok": ok, "job_id": job_id}, HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND)
                return

            if path == "/v1/unload":
                try:
                    self._send_json(state.unload_session(), HTTPStatus.OK)
                except BlockingIOError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.CONFLICT)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            if path == "/v1/restart":
                try:
                    self._send_json(state.request_restart(), HTTPStatus.OK)
                except BlockingIOError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.CONFLICT)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            if path == "/v1/update":
                try:
                    res = state.apply_self_update(body, restart=bool(body.get("restart", True)))
                    self._send_json(res, HTTPStatus.OK)
                except PermissionError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.FORBIDDEN)
                except BlockingIOError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.CONFLICT)
                except (ValueError, UnicodeDecodeError, SyntaxError) as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

        def do_DELETE(self):
            if not self._auth_ok():
                return
            path = urlparse(self.path).path
            if path.startswith("/v1/jobs/"):
                job_id = unquote(path[len("/v1/jobs/"):].strip("/"))
                ok = state.cleanup_job(job_id)
                self._send_json({"ok": ok, "job_id": job_id})
                return
            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

    return RemoteWgpDaemonHandler


def create_daemon_server(
    host: str = "0.0.0.0",
    port: int = 7865,
    *,
    token: str = "",
    wgp_root: Path | None = None,
    cache_dir: Path | None = None,
    cache_max_gb: float = 4.0,
    session_factory: Callable[[Path], Any] | None = None,
    allow_local_paths: bool | None = None,
) -> tuple[ThreadingHTTPServer, DaemonState]:
    eff_local = _rw_help.should_allow_local_paths(host, bool(allow_local_paths)) if allow_local_paths is None else bool(allow_local_paths)
    state = DaemonState(
        token=token, wgp_root=wgp_root, cache_dir=cache_dir,
        cache_max_gb=cache_max_gb, session_factory=session_factory,
        allow_local_paths=eff_local,
    )
    httpd = ThreadingHTTPServer((host, port), _make_handler(state))
    httpd.daemon_threads = True
    state._shutdown_cb = httpd.shutdown
    return httpd, state


def main(argv: list[str] | None = None) -> None:
    _rw_help.load_worker_env_file(_WORKER_ROOT / "remote_wgp_worker.env")
    parser = argparse.ArgumentParser(description="Remote Wan2GP LAN Worker Daemon")
    parser.add_argument("--host", default=os.environ.get("REMOTE_WGP_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("REMOTE_WGP_PORT", "7865")))
    parser.add_argument("--token", default=os.environ.get("REMOTE_WGP_TOKEN", ""))
    parser.add_argument("--wgp-root", default=os.environ.get("WGP_ROOT", ""))
    parser.add_argument("--cache-dir", default=os.environ.get("REMOTE_WGP_CACHE_DIR", ""))
    parser.add_argument("--cache-max-gb", type=float, default=float(os.environ.get("REMOTE_WGP_CACHE_MAX_GB", "4.0")))
    parser.add_argument("--preload", action="store_true", help="Initialize WanGPSession immediately on startup")
    parser.add_argument("--allow-local-paths", action="store_true", help="Allow direct local input/output paths (auto-enabled on loopback)")
    parser.add_argument("--setup", action="store_true", help="Run interactive PC 2 setup wizard and exit")
    args = parser.parse_args(argv)
    if args.setup:
        _rw_help.run_setup_wizard(_WORKER_ROOT, _DAEMON_FILE)
        return

    wgp_root = _rw_help.auto_detect_wgp_root(args.wgp_root, daemon_file=_DAEMON_FILE)
    cache_dir = Path(args.cache_dir).resolve() if args.cache_dir else (_WORKER_ROOT / "remote_wgp_cache")
    httpd, state = create_daemon_server(
        host=args.host, port=args.port, token=args.token,
        wgp_root=wgp_root, cache_dir=cache_dir, cache_max_gb=args.cache_max_gb,
        allow_local_paths=_rw_help.should_allow_local_paths(args.host, bool(args.allow_local_paths)),
    )
    if args.preload:
        print("[RemoteWGP] Preloading Wan2GP session...", flush=True)
        state.get_session()

    print("=" * 72, flush=True)
    print("  AIMusicVideoStudio - Remote Wan2GP Worker Daemon", flush=True)
    print("=" * 72, flush=True)
    print(f"  Listen     : http://{args.host}:{args.port}", flush=True)
    print(f"  Wan2GP     : {wgp_root or '(not found — set --wgp-root)'}", flush=True)
    print(f"  Cache Dir  : {cache_dir} (max {args.cache_max_gb:.1f} GB)", flush=True)
    print(f"  Auth Token : {'ENABLED' if args.token else 'DISABLED (LAN open — set --token for security)'}", flush=True)
    print("=" * 72, flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[RemoteWGP] Shutting down...", flush=True)
    finally:
        httpd.server_close()
        state.close()
    if getattr(state, "_restart_requested", False):
        print("[RemoteWGP] Update applied — restarting daemon...", flush=True)
        if os.environ.get("REMOTE_WGP_WRAPPER") == "1":
            sys.exit(42)
        os.execv(sys.executable, [sys.executable, str(_DAEMON_FILE), *(argv if argv is not None else sys.argv[1:])])


if __name__ == "__main__":
    main()
