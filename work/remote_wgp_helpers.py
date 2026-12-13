"""Standalone helpers for Remote Wan2GP daemon discovery, env config, GPU probing, and self-update.

Zero external dependencies (Python stdlib only); shipped alongside `work/remote_wgp_daemon.py`
in the lightweight PC 2 worker bundle.
"""

from __future__ import annotations

import base64
import gc
import hashlib
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
import uuid
import weakref
from pathlib import Path
from typing import Any, Callable

UPDATE_ALLOWLIST = frozenset({
    "work/remote_wgp_daemon.py",
    "work/remote_wgp_helpers.py",
    "remote_wgp_daemon.py",
    "remote_wgp_helpers.py",
    "scripts/start_remote_wgp_daemon.bat",
    "scripts/start_remote_wgp_daemon.sh",
    "scripts/setup_remote_wgp.bat",
    "setup_remote_wgp.bat",
    "start_remote_wgp.bat",
})


def safe_sha256_token(raw: str) -> str:
    s = str(raw or "").strip().lower()
    if len(s) < 8 or len(s) > 128 or not all(c in "0123456789abcdef" for c in s):
        return ""
    return s


def file_sha256_full(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def probe_gpu_info() -> tuple[str, float]:
    if "torch" in sys.modules:
        try:
            torch = sys.modules["torch"]
            if torch.cuda.is_available():
                props = torch.cuda.get_device_properties(0)
                return str(props.name), round(float(props.total_memory) / (1024 ** 3), 2)
        except Exception:
            pass
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            stderr=subprocess.DEVNULL, text=True, timeout=1.0,
        ).strip().splitlines()
        if out and "," in out[0]:
            name, mem_mb = out[0].split(",", 1)
            return name.strip(), round(float(mem_mb.strip()) / 1024.0, 2)
    except Exception:
        pass
    return "", 0.0


def clear_cuda_cache_if_available() -> None:
    gc.collect()
    try:
        import torch  # type: ignore
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass


def auto_detect_wgp_root(explicit: str = "", daemon_file: Path | None = None) -> Path | None:
    """Finds Wan2GP directory across explicit arg, WGP_ROOT env, local_config.json, and multi-drive Pinokio."""
    if explicit:
        p = Path(explicit).expanduser().resolve()
        if p.is_dir():
            return p
    env_wgp = os.environ.get("WGP_ROOT", "").strip()
    if env_wgp and Path(env_wgp).is_dir():
        return Path(env_wgp).resolve()
    try:
        ws = (daemon_file or Path(__file__)).resolve().parent.parent
        sys.path.insert(0, str(ws))
        from work.pipeline.media_utils import auto_detect_wgp_root as _mw_detect, find_local_config
        cfg = find_local_config(ws)
        cand = (cfg or {}).get("wgp_root") or ((cfg or {}).get("environment") or {}).get("wgp_root")
        if cand and Path(str(cand)).is_dir():
            return Path(str(cand)).resolve()
        det = _mw_detect()
        if det and Path(det).is_dir():
            return Path(det).resolve()
    except Exception:
        pass
    bases = [Path.home() / "pinokio"]
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        bases.append(Path(local_app) / "pinokio")
    for drv in ("C:", "D:", "E:", "F:"):
        bases.append(Path(f"{drv}/pinokio"))
    for base in bases:
        for repo_name in ("wan.git", "Wan2GP.git"):
            cand = base / "api" / repo_name / "app"
            if (cand / "shared" / "api.py").is_file():
                return cand.resolve()
    return None


def load_worker_env_file(env_path: Path) -> None:
    """Loads missing env defaults from remote_wgp_worker.env so standalone launches persist settings."""
    if not env_path.is_file():
        return
    try:
        for raw in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            key, val = k.strip(), v.strip().strip('"').strip("'")
            if key and not os.environ.get(key):
                os.environ[key] = val
    except OSError:
        pass


def should_allow_local_paths(host: str, explicit_flag: bool = False) -> bool:
    """Allows zero-copy local file paths when bound strictly to loopback or explicitly opted in."""
    if explicit_flag:
        return True
    return str(host or "").strip().lower() in ("127.0.0.1", "localhost", "::1")


def resolve_local_input_path(val: Any) -> str | None:
    """Resolves an existing local input file path without copying or hashing."""
    if not isinstance(val, str):
        return None
    s = val.strip()
    if not s or s.startswith("asset://"):
        return None
    try:
        p = Path(s)
        if p.is_file():
            return str(p.resolve())
    except OSError:
        pass
    return None


def schedule_delayed_callback(cb: Callable[[], None] | None, delay_s: float = 0.25, name: str = "wgp-delayed-cb") -> bool:
    """Schedules a one-shot daemon callback (e.g. HTTP server shutdown) after returning the HTTP response."""
    if cb is None:
        return False

    def _run():
        time.sleep(max(0.05, float(delay_s)))
        try:
            cb()
        except Exception:
            pass

    threading.Thread(target=_run, daemon=True, name=name).start()
    return True


_AVAIL_CACHE_LOCK = threading.Lock()
_AVAIL_MODELS_CACHE: dict[int, tuple[Any, float, list[str]]] = {}


def _extract_model_names(raw_m: Any) -> list[str]:
    avail: list[str] = []
    if isinstance(raw_m, dict):
        for k, v in raw_m.items():
            if isinstance(v, dict) and (v.get("available") or str(v.get("status") or "").lower() == "available"):
                avail.append(str(v.get("model_type") or k))
            elif not isinstance(v, dict) and v:
                avail.append(str(k))
    elif isinstance(raw_m, list):
        for x in raw_m:
            if isinstance(x, dict) and (x.get("available") or str(x.get("status") or "").lower() == "available"):
                mt = str(x.get("model_type") or "").strip()
                if mt:
                    avail.append(mt)
            elif isinstance(x, str) and x.strip() and not x.strip().startswith("{"):
                avail.append(x.strip())
    return avail


def collect_available_model_names(sess: Any) -> list[str]:
    """Extracts installed Wan2GP model IDs without blocking `/v1/health` if the session is busy."""
    if sess is None or not hasattr(sess, "list_model_availability"):
        return []
    sid = id(sess)
    cached_list: list[str] = []
    with _AVAIL_CACHE_LOCK:
        entry = _AVAIL_MODELS_CACHE.get(sid)
        if entry is not None:
            ref, ts, cached = entry
            if ref is not None and ref() is sess:
                cached_list = list(cached)
                if cached_list and (time.time() - ts) < 30.0:
                    return cached_list

    box: list[list[str]] = []

    def _query():
        try:
            box.append(_extract_model_names(sess.list_model_availability()))
        except Exception:
            box.append([])

    t = threading.Thread(target=_query, daemon=True, name="wgp-model-avail")
    t.start()
    t.join(timeout=0.75)
    if not box:
        return cached_list
    avail = box[0]
    if avail:
        try:
            sref = weakref.ref(sess)
        except TypeError:
            sref = None
        if sref is not None:
            with _AVAIL_CACHE_LOCK:
                if len(_AVAIL_MODELS_CACHE) > 16:
                    _AVAIL_MODELS_CACHE.clear()
                _AVAIL_MODELS_CACHE[sid] = (sref, time.time(), list(avail))
    return avail


def summarize_active_job(job: dict[str, Any] | None) -> dict[str, Any] | None:
    """Returns a compact UI-safe summary of the daemon's currently executing job for /v1/health."""
    if not isinstance(job, dict) or job.get("status") != "running":
        return None
    meta = job.get("meta") if isinstance(job.get("meta"), dict) else {}
    lp = job.get("last_progress") if isinstance(job.get("last_progress"), dict) else {}
    cancel_req = bool(job.get("cancel_requested"))
    return {
        "job_id": str(job.get("job_id") or ""),
        "status": str(job.get("status") or "running"),
        "cancel_requested": cancel_req,
        "cancelling": cancel_req,
        "model_type": str(job.get("model_type") or ""),
        "filename": str(meta.get("filename") or ""),
        "output_filename": str(meta.get("output_filename") or ""),
        "started_at": job.get("started_at"),
        "updated_at": job.get("updated_at"),
        "phase": "cancelling" if cancel_req else (lp.get("phase") or "rendering"),
        "raw_phase": "Cancelling on GPU (draining step)..." if cancel_req else (lp.get("raw_phase") or lp.get("status") or "Rendering on GPU..."),
        "pct": lp.get("pct") if lp.get("pct") is not None else lp.get("progress"),
        "step": lp.get("step") if lp.get("step") is not None else lp.get("current_step"),
        "total_steps": lp.get("total_steps"),
        "window_index": lp.get("window_index"),
        "window_count": lp.get("window_count"),
    }


def stage_and_apply_update(
    payload: dict[str, Any],
    *,
    worker_root: Path,
    daemon_file: Path,
    target_root: Path | None = None,
    shutdown_cb: Callable[[], None] | None = None,
    restart: bool = True,
) -> tuple[list[str], str, bool]:
    """Verifies checksums and syntax of allowlisted update files, writes them atomically, and schedules restart."""
    entries = list(payload.get("files") or [])
    if not entries and payload.get("code_b64"):
        entries = [{"path": "work/remote_wgp_daemon.py", "content_b64": payload.get("code_b64"), "sha256": payload.get("sha256")}]
    if not entries:
        raise ValueError("No update files supplied")

    root = (target_root or worker_root).resolve()
    staged: list[tuple[Path, bytes, str]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("Each update entry must be an object")
        rel = str(entry.get("path") or "").replace("\\", "/").lstrip("/")
        if rel not in UPDATE_ALLOWLIST or ".." in rel.split("/"):
            raise ValueError(f"Path not allowed in remote update: {rel}")
        raw_b64 = str(entry.get("content_b64") or "")
        raw = base64.b64decode(raw_b64.encode("ascii"), validate=True)
        exp_sha = safe_sha256_token(str(entry.get("sha256") or ""))
        if not exp_sha or hashlib.sha256(raw).hexdigest() != exp_sha:
            raise ValueError(f"Checksum mismatch for {rel}")
        if rel.endswith(".py"):
            compile(raw.decode("utf-8"), rel, "exec")
        if target_root is None and rel in ("work/remote_wgp_daemon.py", "remote_wgp_daemon.py"):
            dest = daemon_file
        elif target_root is None and rel in ("work/remote_wgp_helpers.py", "remote_wgp_helpers.py"):
            dest = daemon_file.with_name("remote_wgp_helpers.py")
        else:
            dest = root / rel
        staged.append((dest, raw, rel))

    updated: list[str] = []
    for dest, raw, rel in staged:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex[:6]}.tmp")
        try:
            tmp.write_bytes(raw)
            os.replace(str(tmp), str(dest))
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        updated.append(rel)

    new_sha = file_sha256_full(daemon_file) if daemon_file.is_file() else ""
    will_restart = bool(restart and shutdown_cb is not None)
    if will_restart:
        def _delayed_shutdown():
            time.sleep(0.25)
            try:
                shutdown_cb()  # type: ignore[misc]
            except Exception:
                pass
        threading.Thread(target=_delayed_shutdown, daemon=True, name="wgp-self-restart").start()
    return updated, new_sha, will_restart


def _local_ipv4_addresses() -> list[str]:
    ips: list[str] = []
    try:
        for res in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = res[4][0]
            if ip and not ip.startswith(("127.", "169.254.")) and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return ips


def run_setup_wizard(worker_root: Path, daemon_file: Path, *, input_fn=input) -> Path:
    """Interactive pure-Python setup wizard writing `remote_wgp_worker.env` on PC 2."""
    env_path = worker_root / "remote_wgp_worker.env"
    load_worker_env_file(env_path)
    print("=" * 72)
    print("  AIMusicVideoStudio - PC 2 Remote GPU Worker Setup")
    print("=" * 72)

    det_wgp = auto_detect_wgp_root(daemon_file=daemon_file)
    cur_wgp = os.environ.get("WGP_ROOT") or (str(det_wgp) if det_wgp else "")
    wgp_hint = cur_wgp or "C:\\pinokio\\api\\wan.git\\app"
    ans_wgp = input_fn(f"[1/4] Wan2GP app folder [{wgp_hint}]: ").strip().strip('"')
    wgp_root = ans_wgp or cur_wgp

    det_py = os.environ.get("PINOKIO_PY", "").strip()
    if not det_py and wgp_root:
        wp = Path(wgp_root)
        for cand in (wp / "venv" / "Scripts" / "python.exe", wp.parent / "env" / "Scripts" / "python.exe", wp / "env" / "Scripts" / "python.exe"):
            if cand.is_file():
                det_py = str(cand)
                break
    ans_py = input_fn(f"[2/4] Wan2GP python.exe [{det_py or sys.executable}]: ").strip().strip('"')
    pinokio_py = ans_py or det_py or sys.executable

    cur_port = os.environ.get("REMOTE_WGP_PORT", "7865").strip() or "7865"
    ans_port = input_fn(f"[3/4] Worker HTTP port [{cur_port}]: ").strip()
    port = ans_port or cur_port

    cur_tok = os.environ.get("REMOTE_WGP_TOKEN", "").strip()
    if cur_tok:
        ans_tok = input_fn(f"[4/4] Shared Auth Token [keep pre-seeded ...{cur_tok[-4:]}]: ").strip()
        tok = ans_tok or cur_tok
    else:
        ans_tok = input_fn("[4/4] Shared Auth Token (Enter to generate secure token): ").strip()
        tok = ans_tok or secrets.token_hex(12)

    lines = [
        "# AIMusicVideoStudio PC 2 Remote Worker Configuration",
        f"REMOTE_WGP_PORT={port}",
        f"REMOTE_WGP_TOKEN={tok}",
    ]
    if wgp_root:
        lines.append(f"WGP_ROOT={wgp_root}")
    if pinokio_py:
        lines.append(f"PINOKIO_PY={pinokio_py}")
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    ips = _local_ipv4_addresses()
    print("\n" + "=" * 72)
    print(f"  Saved       : {env_path}")
    print(f"  LAN URL(s)  : {', '.join(f'http://{ip}:{port}' for ip in ips) if ips else f'http://<PC2_IP>:{port}'}")
    print(f"  Auth Token  : {tok}")
    print(f"  Firewall    : If PC 1 cannot connect, run once in an Admin cmd on PC 2:")
    print(f'                netsh advfirewall firewall add rule name="AIMVS Remote WGP {port}" dir=in action=allow protocol=TCP localport={port} profile=private')
    print("=" * 72 + "\n")
    return env_path
