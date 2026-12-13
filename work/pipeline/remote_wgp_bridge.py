"""LAN Remote Wan2GP session duck-typing WanGPSession for Stage 1 anchors, Stage 2 video, and postprocessing.

Zero third-party dependencies (stdlib urllib only) and independent of fal_bridge.py.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import queue
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from .fal_catalog import dpapi_decrypt_secret, read_local_config
from .media_utils import atomic_write_json, locked_file_op

ASSET_PREFIX = "asset://"
_PATH_SINGLE_KEYS = (
    "image_start", "image_end", "audio_guide", "audio_guide2",
    "video_guide", "video_mask", "video_source", "image_guide", "image_mask",
)
_PATH_LIST_KEYS = ("image_refs", "video_refs")
_UA = "AIMusicVideoStudio-RemoteWGP/1.0"


def run_ffmpeg_atomic(cmd: list[str], out_path: Path) -> None:
    """Runs an FFmpeg command writing into a PID/thread-unique temp file, then atomically replaces out_path."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(f".tmp_{os.getpid()}_{threading.get_ident()}_{out_path.name}")
    replaced_cmd = [str(tmp) if str(arg) == str(out_path) else str(arg) for arg in cmd]
    if replaced_cmd[-1] != str(tmp):
        replaced_cmd[-1] = str(tmp)
    try:
        subprocess.run(replaced_cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if tmp.exists():
            os.replace(str(tmp), str(out_path))
        elif not out_path.exists():
            raise FileNotFoundError(f"FFmpeg did not produce expected output: {tmp}")
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _full_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def resolve_remote_wgp_settings(root_dir: Path | None = None) -> dict[str, Any]:
    """Resolves PC 2 daemon URL, auth token, and timeout from env vars -> local_config.json."""
    cfg_all = read_local_config(root_dir)
    rcfg = dict(cfg_all.get("remote_wgp") or {}) if isinstance(cfg_all.get("remote_wgp"), dict) else {}

    url = (os.environ.get("REMOTE_WGP_URL") or rcfg.get("url") or "").strip().rstrip("/")
    token = os.environ.get("REMOTE_WGP_TOKEN", "").strip()
    if not token:
        dpapi_blob = str(rcfg.get("token_dpapi") or "").strip()
        if dpapi_blob:
            try:
                token = dpapi_decrypt_secret(dpapi_blob).strip()
            except Exception:
                token = ""
        if not token:
            token = str(rcfg.get("token") or "").strip()

    timeout_raw = os.environ.get("REMOTE_WGP_TIMEOUT_S") or rcfg.get("timeout_s") or 7200.0
    return {
        "url": url,
        "token": token,
        "timeout_s": max(60.0, float(timeout_raw)),
        "label": str(rcfg.get("label") or "Remote GPU"),
    }


def resolve_local_wgp_settings(root_dir: Path | None = None) -> dict[str, Any]:
    """Resolves PC 1 Local GPU daemon URL and token exclusively from LOCAL_WGP_* env or local config."""
    cfg_all = read_local_config(root_dir)
    lcfg = dict(cfg_all.get("local_wgp") or {}) if isinstance(cfg_all.get("local_wgp"), dict) else {}
    url = (os.environ.get("LOCAL_WGP_URL") or lcfg.get("url") or "").strip().rstrip("/")
    token = (os.environ.get("LOCAL_WGP_TOKEN") or lcfg.get("token") or "").strip()
    timeout_raw = os.environ.get("LOCAL_WGP_TIMEOUT_S") or lcfg.get("timeout_s") or 7200.0
    return {
        "url": url,
        "token": token,
        "timeout_s": max(60.0, float(timeout_raw)),
        "label": "Local GPU",
    }


class _RemoteEventStream:
    def __init__(self) -> None:
        self._q: queue.Queue = queue.Queue()
        self._done = object()

    def push_progress(self, **kwargs) -> None:
        kwargs.setdefault("status", kwargs.get("raw_phase", ""))
        self._q.put(SimpleNamespace(kind="progress", data=SimpleNamespace(**kwargs)))

    def push_error(self, msg: str) -> None:
        self._q.put(SimpleNamespace(kind="error", data=SimpleNamespace(message=str(msg))))

    def close(self) -> None:
        self._q.put(self._done)

    def iter(self, timeout: float = 0.25):
        while True:
            try:
                item = self._q.get(timeout=timeout)
            except queue.Empty:
                continue
            if item is self._done:
                break
            yield item

    def iter_with_heartbeats(self, timeout: float = 0.25):
        while True:
            try:
                item = self._q.get(timeout=timeout)
            except queue.Empty:
                yield None
                continue
            if item is self._done:
                break
            yield item


@dataclass
class RemoteJobResult:
    success: bool
    generated_files: list[str]
    errors: list[Any]
    job_id: str = ""


class RemoteJobHandle:
    def __init__(self) -> None:
        self.events = _RemoteEventStream()
        self._result: RemoteJobResult | None = None
        self._cancel_cb = None
        self.cancelled = False
        self._done_ev = threading.Event()

    def set_cancel_cb(self, cb) -> None:
        self._cancel_cb = cb
        if self.cancelled and cb:
            try:
                cb()
            except Exception:
                pass

    def cancel(self) -> None:
        self.cancelled = True
        if self._cancel_cb:
            try:
                self._cancel_cb()
            except Exception:
                pass

    def finish(self, result: RemoteJobResult) -> None:
        self._result = result
        self._done_ev.set()
        self.events.close()

    def result(self) -> RemoteJobResult:
        self._done_ev.wait()
        return self._result or RemoteJobResult(False, [], [SimpleNamespace(message="No remote result")])


class RemoteWgpSession:
    """Executes Wan2GP anchor, video, and postprocessing tasks on PC 2 over LAN HTTP."""

    def __init__(self, ctx, *, base_url: str = "", token: str = "", timeout_s: float | None = None, direct_local: bool = False):
        self.ctx = ctx
        self.direct_local = bool(direct_local)
        resolved = resolve_remote_wgp_settings(getattr(ctx, "project_dir", None)) if not self.direct_local else resolve_local_wgp_settings(getattr(ctx, "project_dir", None))
        self.base_url = (base_url or resolved["url"]).strip().rstrip("/")
        self.token = token if token != "" else resolved["token"]
        self.timeout_s = float(timeout_s if timeout_s is not None else resolved["timeout_s"])
        self._lock = threading.Lock()
        self._defaults_cache: dict[str, dict[str, Any]] = {}
        self._active_handle: RemoteJobHandle | None = None
        self._cache_path = None if self.direct_local else (Path(ctx.jobs_dir) / "remote_wgp_upload_cache.json" if (ctx and hasattr(ctx, "jobs_dir")) else None)
        self._upload_cache: dict[str, str] = self._load_upload_cache()

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        h = {"User-Agent": _UA}
        if self.token:
            h["X-Worker-Token"] = self.token
        if extra:
            h.update(extra)
        return h

    def _require_url(self) -> str:
        if not self.base_url:
            raise RuntimeError("Remote GPU URL is not configured. Configure PC 2 in Studio Settings -> Remote GPU.")
        return self.base_url

    def _load_upload_cache(self) -> dict[str, str]:
        if self._cache_path and self._cache_path.is_file():
            try:
                with locked_file_op(self._cache_path.with_suffix(".lock")):
                    d = json.loads(self._cache_path.read_text(encoding="utf-8"))
                    return d if isinstance(d, dict) else {}
            except Exception:
                pass
        return {}

    def _save_upload_cache(self) -> None:
        if not self._cache_path:
            return
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            with locked_file_op(self._cache_path.with_suffix(".lock")):
                disk: dict[str, str] = {}
                if self._cache_path.is_file():
                    try:
                        loaded = json.loads(self._cache_path.read_text(encoding="utf-8"))
                        if isinstance(loaded, dict):
                            disk = loaded
                    except Exception:
                        pass
                disk.update(self._upload_cache)
                self._upload_cache = disk
                atomic_write_json(self._cache_path, disk)
        except Exception:
            pass

    def _req_json(self, path: str, method: str = "GET", payload: dict | None = None, timeout: float = 30.0) -> dict[str, Any]:
        url = f"{self._require_url()}{path}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = self._headers({"Content-Type": "application/json"} if payload is not None else None)
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = (exc.read() or b"").decode("utf-8", errors="replace").strip()[:400]
            except Exception:
                pass
            raise RuntimeError(f"Remote GPU HTTP {exc.code} on {path}: {body or exc.reason}") from exc
        except urllib.error.URLError as exc:
            raise ConnectionError(f"Remote GPU unreachable ({self.base_url}): {exc.reason}") from exc

    def _head_asset(self, sha: str) -> bool:
        url = f"{self._require_url()}/v1/assets/{sha}"
        req = urllib.request.Request(url, headers=self._headers(), method="HEAD")
        try:
            with urllib.request.urlopen(req, timeout=15.0) as resp:
                return int(getattr(resp, "status", 200)) == 200
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return False
            raise RuntimeError(f"Remote GPU HTTP {exc.code} checking asset {sha[:12]}") from exc
        except urllib.error.URLError as exc:
            raise ConnectionError(f"Remote GPU unreachable ({self.base_url}): {exc.reason}") from exc

    def _stream_put_file(self, url_path: str, file_path: Path, timeout: float = 180.0) -> None:
        """Streams a binary file upload in 1 MB chunks without loading the entire asset into RAM."""
        parsed = urllib.parse.urlparse(f"{self._require_url()}{url_path}")
        cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        target = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        fsize = int(file_path.stat().st_size)
        hdrs = self._headers({"Content-Type": "application/octet-stream", "Content-Length": str(fsize)})
        conn = cls(parsed.hostname, port, timeout=timeout)
        try:
            conn.putrequest("PUT", target)
            for hk, hv in hdrs.items():
                conn.putheader(hk, hv)
            conn.endheaders()
            with open(file_path, "rb") as fh:
                while True:
                    chunk = fh.read(1024 * 1024)
                    if not chunk:
                        break
                    conn.send(chunk)
            resp = conn.getresponse()
            body = (resp.read() or b"").decode("utf-8", errors="replace").strip()[:300]
            if resp.status >= 400:
                raise RuntimeError(f"Remote GPU asset upload HTTP {resp.status} ({file_path.name}): {body or resp.reason}")
        except OSError as exc:
            raise ConnectionError(f"Remote GPU unreachable during upload ({file_path.name}): {exc}") from exc
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def upload_asset(self, local_path: str | Path) -> str:
        s = str(local_path or "").strip()
        if not s or s.startswith(ASSET_PREFIX):
            return s
        p = Path(s)
        if not p.is_file():
            raise FileNotFoundError(f"GPU input asset missing on PC 1: {p}")
        if self.direct_local:
            return str(p.resolve())
        sha = _full_sha256(p)
        ext = (p.suffix.lower() or ".bin")
        uri = f"{ASSET_PREFIX}{sha}{ext}"
        if self._head_asset(sha):
            with self._lock:
                self._upload_cache[f"{self.base_url}|{sha}:{ext}"] = uri
            return uri

        q_ext = urllib.parse.quote(ext)
        self._stream_put_file(f"/v1/assets/{sha}?ext={q_ext}", p, timeout=180.0)

        with self._lock:
            self._upload_cache[f"{self.base_url}|{sha}:{ext}"] = uri
            self._save_upload_cache()
        return uri

    def _prepare_remote_task(self, task_cfg: dict[str, Any]) -> dict[str, Any]:
        clean = {
            k: v for k, v in task_cfg.items()
            if not str(k).startswith("_") and k not in ("render_start", "render_end", "backend")
        }
        for k in _PATH_SINGLE_KEYS:
            val = clean.get(k)
            if isinstance(val, str) and val.strip() and Path(val).is_file():
                clean[k] = self.upload_asset(val)
        for k in _PATH_LIST_KEYS:
            val = clean.get(k)
            if isinstance(val, list):
                clean[k] = [self.upload_asset(r) if (isinstance(r, str) and r.strip() and Path(r).is_file()) else r for r in val]
            elif isinstance(val, str) and val.strip() and Path(val).is_file():
                clean[k] = self.upload_asset(val)
        return clean

    def _download_output(self, job_id: str, idx: int, out_dir: Path, stem_hint: str) -> Path:
        url = f"{self._require_url()}/v1/jobs/{urllib.parse.quote(job_id)}/output/{idx}"
        req = urllib.request.Request(url, headers=self._headers(), method="GET")
        out_dir.mkdir(parents=True, exist_ok=True)
        tmp = out_dir / f".remote_dl_{job_id}_{idx}.tmp"
        try:
            with urllib.request.urlopen(req, timeout=300.0) as resp:
                exp_sha = (resp.headers.get("X-File-SHA256") or "").strip().lower()
                rem_name = (resp.headers.get("X-Filename") or "").strip()
                ext = Path(rem_name).suffix if rem_name else ".mp4"
                h = hashlib.sha256()
                with open(tmp, "wb") as fh:
                    while True:
                        chunk = resp.read(1024 * 1024)
                        if not chunk:
                            break
                        fh.write(chunk)
                        h.update(chunk)
            actual_sha = h.hexdigest()
            if exp_sha and actual_sha != exp_sha:
                raise IOError(f"Remote output checksum mismatch ({actual_sha[:12]} != {exp_sha[:12]})")
            safe_stem = "".join(c if (c.isalnum() or c in "._-") else "_" for c in str(stem_hint or job_id))[:64]
            final_path = out_dir / f".remote_out_{safe_stem}_{job_id}{ext}"
            os.replace(str(tmp), str(final_path))
            return final_path
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def _cleanup_remote_job(self, job_id: str) -> None:
        try:
            self._req_json(f"/v1/jobs/{urllib.parse.quote(job_id)}", method="DELETE", timeout=10.0)
        except Exception:
            pass

    def get_default_settings(self, model_type: str) -> dict[str, Any]:
        with self._lock:
            if model_type in self._defaults_cache:
                return dict(self._defaults_cache[model_type])
        try:
            resp = self._req_json("/v1/defaults", method="POST", payload={"model_type": model_type}, timeout=120.0)
            defs = resp.get("settings")
            if isinstance(defs, dict):
                with self._lock:
                    self._defaults_cache[model_type] = dict(defs)
                return dict(defs)
        except Exception:
            pass
        return {"model_type": model_type, "custom_settings": {}}

    def _collect_local_or_download(
        self, job_id: str, idx: int, out_dir: Path, stem_hint: str, local_paths: list[str] | None = None
    ) -> Path:
        if self.direct_local and isinstance(local_paths, list) and idx < len(local_paths):
            src_raw = str(local_paths[idx] or "").strip()
            if src_raw:
                src_p = Path(src_raw)
                if src_p.is_file():
                    out_dir.mkdir(parents=True, exist_ok=True)
                    ext = src_p.suffix or ".mp4"
                    safe_stem = "".join(c if (c.isalnum() or c in "._-") else "_" for c in str(stem_hint or job_id))[:64]
                    final_path = out_dir / f".local_out_{safe_stem}_{job_id}{ext}"
                    shutil.copy2(str(src_p), str(final_path))
                    return final_path
        return self._download_output(job_id, idx, out_dir, stem_hint)

    def _probe_health_job_alive(self, job_id: str) -> tuple[bool, bool, dict[str, Any] | None]:
        """Checks `/v1/health` to confirm whether `job_id` is still running on the daemon."""
        try:
            h = self._req_json("/v1/health", timeout=6.0)
            if isinstance(h, dict) and h.get("ok", True):
                aj_id = str(h.get("active_job_id") or "")
                return True, bool(h.get("busy")) and aj_id == str(job_id), h
        except (TimeoutError, ConnectionError, OSError, RuntimeError, ValueError):
            pass
        return False, False, None

    def _poll_remote_job(
        self, job_id: str, out_dir: Path, stem_hint: str, *, handle: RemoteJobHandle | None = None
    ) -> RemoteJobResult:
        """Polls a running `/v1/jobs/<id>` job until completion/cancel/failure and collects outputs."""
        gpu_lbl = "Local GPU Daemon" if self.direct_local else "Remote GPU"
        def _cancel_remote():
            try:
                self._req_json(f"/v1/jobs/{urllib.parse.quote(job_id)}/cancel", method="POST", payload={}, timeout=10.0)
            except Exception:
                pass

        if handle is not None:
            handle.set_cancel_cb(_cancel_remote)
        since, t0, poll_err_streak = 0, time.time(), 0
        max_poll_errs = max(1, int(getattr(self, "_POLL_MAX_ERRORS", 12)))
        backoff_cap_s = max(0.05, float(getattr(self, "_POLL_BACKOFF_CAP_S", 5.0)))
        inc_q = "&include_paths=1" if self.direct_local else ""
        while True:
            if time.time() - t0 > self.timeout_s:
                _cancel_remote()
                _, _, h_end = self._probe_health_job_alive(job_id)
                busy_note = f" ({gpu_lbl} is still cancelling/busy — wait for it to finish before retrying)" if (h_end and h_end.get("busy")) else ""
                raise TimeoutError(f"{gpu_lbl} job {job_id} timed out after {int(self.timeout_s)}s{busy_note}")
            try:
                snap = self._req_json(f"/v1/jobs/{urllib.parse.quote(job_id)}?since={since}&wait=2.0{inc_q}", timeout=90.0)
                poll_err_streak = 0
            except (TimeoutError, ConnectionError, OSError) as poll_exc:
                if handle is not None and handle.cancelled:
                    raise RuntimeError("Cancelled") from poll_exc
                reachable, still_alive, h_live = self._probe_health_job_alive(job_id)
                if still_alive and (time.time() - t0) <= self.timeout_s:
                    poll_err_streak = 0
                    if handle is not None:
                        aj = h_live.get("active_job") if isinstance(h_live, dict) and isinstance(h_live.get("active_job"), dict) else {}
                        handle.events.push_progress(
                            phase=aj.get("phase") or "waiting",
                            raw_phase=aj.get("raw_phase") or f"Reconnecting to active {gpu_lbl} job...",
                            status=f"Reconnecting to active {gpu_lbl} job...",
                        )
                    time.sleep(min(2.0, backoff_cap_s))
                    continue
                poll_err_streak += 1
                if poll_err_streak >= max_poll_errs or (time.time() - t0) > self.timeout_s:
                    _cancel_remote()
                    _, _, h_end = self._probe_health_job_alive(job_id)
                    busy_note = f" ({gpu_lbl} is still cancelling/busy — wait for it to finish before retrying)" if (h_end and h_end.get("busy")) else ""
                    raise RuntimeError(f"{gpu_lbl} poll failed after {poll_err_streak} attempts: {poll_exc}{busy_note}") from poll_exc
                if handle is not None:
                    handle.events.push_progress(
                        phase="waiting",
                        raw_phase=f"Waiting for {gpu_lbl} ({poll_err_streak}/{max_poll_errs})...",
                        status=f"Waiting for {gpu_lbl} ({poll_err_streak}/{max_poll_errs})...",
                    )
                time.sleep(min(backoff_cap_s, 0.5 * poll_err_streak))
                continue
            for ev in snap.get("events") or []:
                since = max(since, int(ev.get("seq") or 0))
                if handle is not None:
                    data = ev.get("data") or {}
                    if ev.get("kind") == "progress":
                        handle.events.push_progress(**data)
                    elif ev.get("kind") == "error":
                        handle.events.push_error(str(data.get("message") or f"{gpu_lbl} error"))
            st = str(snap.get("status") or "")
            if st == "completed":
                count = int(snap.get("output_count") or 0)
                if count <= 0:
                    raise RuntimeError(f"{gpu_lbl} completed with no output files")
                if handle is not None and not self.direct_local:
                    handle.events.push_progress(
                        phase="downloading", raw_phase="Downloading result from Remote GPU...",
                        status="Downloading result from Remote GPU...", progress=98.0,
                    )
                out_paths = snap.get("output_paths") if isinstance(snap.get("output_paths"), list) else None
                downloaded = [str(self._collect_local_or_download(job_id, i, out_dir, stem_hint, out_paths)) for i in range(count)]
                self._cleanup_remote_job(job_id)
                return RemoteJobResult(True, downloaded, [], job_id=job_id)
            if st in ("cancelled", "failed"):
                self._cleanup_remote_job(job_id)
                default_err = "Cancelled" if st == "cancelled" else f"{gpu_lbl} job failed"
                errs = [SimpleNamespace(message=str(e)) for e in (snap.get("errors") or [default_err])]
                return RemoteJobResult(False, [], errs, job_id=job_id)
            time.sleep(0.1)

    def submit_task(self, task_cfg: dict[str, Any]) -> RemoteJobHandle:
        handle = RemoteJobHandle()
        self._active_handle = handle
        is_image = int(task_cfg.get("image_mode", 0) or 0) == 1
        out_dir = Path(getattr(self.ctx, "anchors_dir" if is_image else "renders_dir", Path(".")))
        stem_hint = str(task_cfg.get("output_filename") or "remote")

        def _worker():
            job_id = f"j_{uuid.uuid4().hex[:12]}"
            try:
                prep_msg = "Preparing Local GPU job..." if self.direct_local else "Syncing input assets to Remote GPU..."
                handle.events.push_progress(
                    phase="uploading", raw_phase=prep_msg,
                    status=prep_msg, progress=0.0,
                )
                prepared = self._prepare_remote_task(task_cfg)
                if handle.cancelled:
                    raise RuntimeError("Cancelled")
                self._req_json("/v1/jobs", method="POST", payload={"job_id": job_id, "task_cfg": prepared}, timeout=30.0)
                handle.finish(self._poll_remote_job(job_id, out_dir, stem_hint, handle=handle))
            except Exception as exc:
                msg = str(exc)
                handle.events.push_error(msg)
                handle.finish(RemoteJobResult(False, [], [SimpleNamespace(message=msg)], job_id=job_id))

        threading.Thread(target=_worker, daemon=True, name=f"remote-wgp-{stem_hint[:24]}").start()
        return handle

    def run_media_postprocessing(self, video_path: str, **kwargs) -> RemoteJobResult:
        src = Path(video_path)
        job_id = ""
        handle = RemoteJobHandle()
        self._active_handle = handle
        try:
            uri = self.upload_asset(src)
            pp_kwargs = dict(kwargs)
            ref_imgs = pp_kwargs.get("postprocessing_reference_images")
            if isinstance(ref_imgs, list):
                pp_kwargs["postprocessing_reference_images"] = [
                    self.upload_asset(r) if (isinstance(r, str) and r.strip() and Path(r).is_file()) else r
                    for r in ref_imgs
                ]
            resp = self._req_json(
                "/v1/postprocess",
                method="POST",
                payload={"video_uri": uri, "kwargs": pp_kwargs, "async": True},
                timeout=30.0,
            )
            job_id = str(resp.get("job_id") or "")
            if resp.get("status") == "running" and job_id:
                res = self._poll_remote_job(job_id, src.parent, f"pp_{src.stem}", handle=handle)
                handle.finish(res)
                return res
            if not resp.get("success"):
                errs = [SimpleNamespace(message=str(e)) for e in (resp.get("errors") or ["Remote postprocessing failed"])]
                res = RemoteJobResult(False, [], errs, job_id=job_id)
                handle.finish(res)
                return res
            out_path = self._download_output(job_id, 0, src.parent, f"pp_{src.stem}")
            self._cleanup_remote_job(job_id)
            res = RemoteJobResult(True, [str(out_path)], [], job_id=job_id)
            handle.finish(res)
            return res
        except Exception as exc:
            if job_id:
                self._cleanup_remote_job(job_id)
            res = RemoteJobResult(False, [], [SimpleNamespace(message=str(exc))], job_id=job_id)
            handle.finish(res)
            return res

    def cancel(self) -> None:
        if self._active_handle is not None:
            self._active_handle.cancel()

    def close(self) -> None:
        with self._lock:
            self._save_upload_cache()


class LocalDaemonWgpSession(RemoteWgpSession):
    """Same-machine Wan2GP session routed through loopback `remote_wgp_daemon.py` (`LOCAL_WGP_URL`)."""

    def __init__(self, ctx, *, base_url: str = "", token: str = "", timeout_s: float | None = None):
        super().__init__(ctx, base_url=base_url, token=token, timeout_s=timeout_s, direct_local=True)
