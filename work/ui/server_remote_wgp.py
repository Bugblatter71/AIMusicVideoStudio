"""Remote Wan2GP (PC 2) configuration, health probing, speed-aware work-stealing, and OOM failover."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from http import HTTPStatus
from pathlib import Path
from typing import Any

try:
    from pipeline.fal_catalog import dpapi_decrypt_secret, dpapi_encrypt_secret, dpapi_is_supported, read_local_config, write_local_config
except ImportError:
    from work.pipeline.fal_catalog import dpapi_decrypt_secret, dpapi_encrypt_secret, dpapi_is_supported, read_local_config, write_local_config

DEFAULT_REMOTE_WGP_CFG: dict[str, Any] = {
    "enabled": False,
    "label": "RTX 3070",
    "url": "",
    "assist_local_queue": True,
    "prefer_stages": ["anchor", "scene"],
    "prefer_shortest_first": True,
    "max_width": None,
    "max_height": None,
    "max_frames": None,
    "allow_spatial_upsampling": True,
    "allow_chained_refiners": True,
    "allow_two_pass_p2": True,
    "require_installed_models": False,
    "fallback_to_local_on_oom": True,
    "timeout_s": 7200,
}

_health_lock = threading.Lock()
_health_cache: dict[str, Any] = {
    "online": False, "checked_at": 0.0, "hostname": "", "gpu_name": "",
    "vram_gb": 0.0, "busy": False, "active_job_id": "", "active_job": None, "loaded_model": "", "available_models": [],
    "remote_daemon_sha256": "", "local_daemon_sha256": "", "supports_self_update": False, "update_available": False,
    "error": "",
}
_health_refresh_inflight = False
_WORKER_PACK_FILES = (
    "work/remote_wgp_daemon.py",
    "work/remote_wgp_helpers.py",
    "scripts/start_remote_wgp_daemon.bat",
    "scripts/start_remote_wgp_daemon.sh",
    "scripts/setup_remote_wgp.bat",
    "REMOTE_WGP_SETUP.md",
)
_PUSH_UPDATE_FILES = (
    "work/remote_wgp_daemon.py",
    "work/remote_wgp_helpers.py",
    "scripts/start_remote_wgp_daemon.bat",
    "scripts/start_remote_wgp_daemon.sh",
    "scripts/setup_remote_wgp.bat",
)
_OFFLINE_MARKERS = ("unreachable", "connection refused", "timed out", "connectionerror", "winerror 10061", "winerror 10060", "urlopen error")
_REMOTE_OOM_MARKERS = (
    "oom", "out of memory", "outofmemoryerror", "cudaerrormemoryallocation",
    "allocation on device", "unsufficient vram", "insufficient vram", "not enough vram",
)
_REMOTE_BUSY_MARKERS = ("already busy running another job", "http 409 on /v1/jobs", "still cancelling/busy")


def _srv():
    mod = sys.modules.get("work.ui.server") or sys.modules.get("ui.server") or sys.modules.get("server")
    if mod is not None:
        return mod
    try:
        from work.ui import server
        return server
    except ImportError:
        import server
        return server


def _workspace_root() -> Path | None:
    srv = _srv()
    ws = getattr(srv, "WORKSPACE_ROOT", None)
    return Path(ws) if ws else None


def _decode_token(raw_cfg: dict[str, Any]) -> str:
    dp = str(raw_cfg.get("token_dpapi") or "").strip()
    if dp:
        try:
            return dpapi_decrypt_secret(dp).strip()
        except Exception:
            pass
    return str(raw_cfg.get("token") or "").strip()


def _mask_token(tok: str) -> str:
    return f"…{tok[-4:]}" if len(tok) >= 4 else ("set" if tok else "")


def get_remote_wgp_config(root_dir: Path | None = None, *, include_secret: bool = False) -> dict[str, Any]:
    cfg_all = read_local_config(root_dir or _workspace_root())
    raw = cfg_all.get("remote_wgp") if isinstance(cfg_all.get("remote_wgp"), dict) else {}
    merged = {**DEFAULT_REMOTE_WGP_CFG, **{k: v for k, v in raw.items() if k in DEFAULT_REMOTE_WGP_CFG}}
    merged["url"] = str(merged.get("url") or "").strip().rstrip("/")
    tok = _decode_token(raw)
    merged["token_configured"] = bool(tok)
    merged["token_hint"] = _mask_token(tok)
    if include_secret:
        merged["token"] = tok
    return merged


def save_remote_wgp_config(updates: dict[str, Any], root_dir: Path | None = None) -> dict[str, Any]:
    rdir = root_dir or _workspace_root()
    cfg_all = read_local_config(rdir)
    cur = dict(cfg_all.get("remote_wgp") or {}) if isinstance(cfg_all.get("remote_wgp"), dict) else {}

    if "url" in updates:
        u = str(updates.get("url") or "").strip().rstrip("/")
        if u and not u.startswith(("http://", "https://")):
            u = f"http://{u}"
        cur["url"] = u
    if "label" in updates:
        cur["label"] = str(updates.get("label") or "Remote GPU").strip()[:40] or "Remote GPU"
    for bk in ("enabled", "assist_local_queue", "prefer_shortest_first", "allow_spatial_upsampling", "allow_chained_refiners", "allow_two_pass_p2", "require_installed_models", "fallback_to_local_on_oom"):
        if bk in updates:
            cur[bk] = bool(updates[bk])
    if "prefer_stages" in updates and isinstance(updates["prefer_stages"], list):
        stages = [str(s).strip().lower() for s in updates["prefer_stages"] if str(s).strip().lower() in ("anchor", "scene")]
        if stages:
            cur["prefer_stages"] = stages
    for nk in ("max_width", "max_height", "max_frames"):
        if nk in updates:
            val = updates[nk]
            if val in (None, "", 0, "0"):
                cur[nk] = None
            else:
                iv = int(val)
                cur[nk] = iv if iv > 0 else None
    if "timeout_s" in updates and updates["timeout_s"] not in (None, ""):
        cur["timeout_s"] = max(60, int(float(updates["timeout_s"])))

    if "token" in updates:
        raw_tok = updates["token"]
        if raw_tok == "":
            cur.pop("token", None)
            cur.pop("token_dpapi", None)
        elif isinstance(raw_tok, str) and raw_tok.strip():
            clean_t = raw_tok.strip()
            if dpapi_is_supported():
                cur["token_dpapi"] = dpapi_encrypt_secret(clean_t)
                cur.pop("token", None)
            else:
                cur["token"] = clean_t
                cur.pop("token_dpapi", None)

    write_local_config({"remote_wgp": cur}, root_dir=rdir)
    return get_remote_wgp_config(rdir)


def _resolved_repo_root(root_dir: Path | None = None) -> Path:
    return Path(root_dir or _workspace_root() or Path(__file__).resolve().parent.parent.parent).resolve()


def get_local_daemon_sha256(root_dir: Path | None = None) -> str:
    """Computes current SHA-256 of PC 1's `work/remote_wgp_daemon.py` for PC 2 drift detection."""
    p = _resolved_repo_root(root_dir) / "work" / "remote_wgp_daemon.py"
    if not p.is_file():
        return ""
    try:
        return hashlib.sha256(p.read_bytes()).hexdigest()
    except OSError:
        return ""


def get_cached_health() -> dict[str, Any]:
    with _health_lock:
        snap = dict(_health_cache)
    local_sha = get_local_daemon_sha256()
    if local_sha:
        snap["local_daemon_sha256"] = local_sha
        rem_sha = str(snap.get("remote_daemon_sha256") or "")
        snap["update_available"] = bool(snap.get("online") and rem_sha and rem_sha != local_sha)
    return snap


def note_remote_loaded_model(model_type: str) -> None:
    if not model_type:
        return
    with _health_lock:
        _health_cache["loaded_model"] = str(model_type)


def probe_remote_wgp_health(url: str = "", token: str = "", timeout_s: float = 3.0, root_dir: Path | None = None) -> dict[str, Any]:
    cfg = get_remote_wgp_config(root_dir, include_secret=True)
    eff_url = (url or cfg.get("url") or "").strip().rstrip("/")
    eff_tok = token if token else str(cfg.get("token") or "")
    local_sha = get_local_daemon_sha256(root_dir)
    if not eff_url:
        snap = {
            "online": False, "checked_at": round(time.time(), 2), "hostname": "", "gpu_name": "",
            "vram_gb": 0.0, "busy": False, "active_job_id": "", "active_job": None, "loaded_model": "", "available_models": [],
            "remote_daemon_sha256": "", "local_daemon_sha256": local_sha, "supports_self_update": False, "update_available": False,
            "error": "Remote GPU URL not configured",
        }
        with _health_lock:
            _health_cache.update(snap)
        return snap

    headers = {"User-Agent": "AIMusicVideoStudio/1.0"}
    if eff_tok:
        headers["X-Worker-Token"] = eff_tok
    req = urllib.request.Request(f"{eff_url}/v1/health", headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        rem_sha = str(data.get("daemon_sha256") or "")
        snap = {
            "online": bool(data.get("ok", True)),
            "checked_at": round(time.time(), 2),
            "hostname": str(data.get("hostname") or ""),
            "gpu_name": str(data.get("gpu_name") or ""),
            "vram_gb": float(data.get("vram_gb") or 0.0),
            "busy": bool(data.get("busy", False)),
            "active_job_id": str(data.get("active_job_id") or ""),
            "active_job": data.get("active_job") if isinstance(data.get("active_job"), dict) else None,
            "loaded_model": str(data.get("loaded_model") or ""),
            "available_models": list(data.get("available_models") or []),
            "remote_daemon_sha256": rem_sha,
            "local_daemon_sha256": local_sha,
            "supports_self_update": bool(data.get("supports_self_update", False)),
            "update_available": bool(rem_sha and local_sha and rem_sha != local_sha),
            "error": "",
        }
    except urllib.error.HTTPError as exc:
        msg = "Invalid auth token (HTTP 401)" if exc.code == 401 else f"HTTP {exc.code}: {exc.reason}"
        snap = {
            "online": False, "checked_at": round(time.time(), 2), "hostname": "", "gpu_name": "",
            "vram_gb": 0.0, "busy": False, "active_job_id": "", "active_job": None, "loaded_model": "", "available_models": [],
            "remote_daemon_sha256": "", "local_daemon_sha256": local_sha, "supports_self_update": False, "update_available": False,
            "error": msg,
        }
    except Exception as exc:
        snap = {
            "online": False, "checked_at": round(time.time(), 2), "hostname": "", "gpu_name": "",
            "vram_gb": 0.0, "busy": False, "active_job_id": "", "active_job": None, "loaded_model": "", "available_models": [],
            "remote_daemon_sha256": "", "local_daemon_sha256": local_sha, "supports_self_update": False, "update_available": False,
            "error": str(exc),
        }
    with _health_lock:
        prev_online = bool(_health_cache.get("online"))
        prev_busy = bool(_health_cache.get("busy"))
        _health_cache.update(snap)
    if snap.get("online") and not snap.get("busy") and (prev_busy or not prev_online):
        _maybe_wake_resumed_remote_engine()
    return snap


def _maybe_wake_resumed_remote_engine() -> None:
    """Resumes `remote_wgp` automatically when PC 2 transitions back to online & idle mid-queue."""
    srv = _srv()
    if srv is None or not getattr(srv, "queue_worker_active", False):
        return
    if not bool((getattr(srv, "enabled_engines", {}) or {}).get("remote_wgp", False)):
        return
    render_lock = getattr(srv, "render_lock", None)
    if render_lock is None:
        return
    woke, slug = False, ""
    with render_lock:
        fe = getattr(srv, "_session_failed_engines", None)
        if isinstance(fe, set) and "remote_wgp" in fe:
            fe.discard("remote_wgp")
            woke = True
        slug = str((getattr(srv, "render_status", {}) or {}).get("current_project") or "")
    if woke and slug:
        if hasattr(srv, "broadcast_log"):
            srv.broadcast_log("[Studio UI Queue] [Remote GPU] PC 2 is idle and online — resuming queued Remote GPU work.")
        wake_fn = getattr(srv, "wake_enabled_engine_workers", None)
        if callable(wake_fn):
            try:
                wake_fn(srv, slug)
            except Exception:
                pass


def _clean_available_models(raw: Any) -> set[str]:
    out: set[str] = set()
    if isinstance(raw, (list, tuple, set)):
        for entry in raw:
            if isinstance(entry, dict):
                if entry.get("available") or str(entry.get("status") or "").lower() == "available":
                    mt = str(entry.get("model_type") or "").strip()
                    if mt:
                        out.add(mt)
            elif isinstance(entry, str):
                s = entry.strip()
                if s and not s.startswith("{"):
                    out.add(s)
    return out


def clear_remote_excluded_stems(srv, items: list[dict] | None = None) -> None:
    """Clears session-level PC 2 OOM exclusions globally or for retried queue items."""
    excl = getattr(srv, "_remote_wgp_excluded_stems", None) if srv is not None else None
    if not isinstance(excl, set) or not excl:
        return
    if items is None:
        excl.clear()
        return
    for it in items:
        fn = str((it or {}).get("output_filename") or "")
        if fn:
            excl.discard(fn)


def ensure_recent_remote_health(max_age_s: float = 15.0, timeout_s: float = 1.5, root_dir: Path | None = None) -> dict[str, Any]:
    """Refreshes cached PC 2 health on queue start when configured and online cache is missing or stale."""
    cfg = get_remote_wgp_config(root_dir)
    if not cfg.get("url"):
        return get_cached_health()
    snap = get_cached_health()
    age = time.time() - float(snap.get("checked_at") or 0.0)
    if snap.get("online") and age < float(max_age_s):
        return snap
    return probe_remote_wgp_health(url=cfg["url"], timeout_s=timeout_s, root_dir=root_dir)


def get_status_remote_health(max_age_s: float = 4.0, *, refresh_async: bool = True, root_dir: Path | None = None) -> dict[str, Any]:
    """Returns cached PC 2 health immediately and triggers a non-blocking background probe when stale."""
    global _health_refresh_inflight
    snap = get_cached_health()
    cfg = get_remote_wgp_config(root_dir)
    url = str(cfg.get("url") or "").strip()
    if not url:
        return snap
    checked_at = float(snap.get("checked_at") or 0.0)
    age = time.time() - checked_at
    if checked_at <= 0.0:
        return probe_remote_wgp_health(url=url, timeout_s=1.2, root_dir=root_dir)
    if refresh_async and age >= float(max_age_s) and not _health_refresh_inflight:
        with _health_lock:
            if not _health_refresh_inflight:
                _health_refresh_inflight = True

                def _bg():
                    global _health_refresh_inflight
                    try:
                        probe_remote_wgp_health(url=url, timeout_s=1.8, root_dir=root_dir)
                    except Exception:
                        pass
                    finally:
                        with _health_lock:
                            _health_refresh_inflight = False

                threading.Thread(target=_bg, daemon=True, name="rwgp-health-poll").start()
    return snap


def pre_claim_remote_wgp_check(srv, root_dir: Path | None = None) -> bool:
    """Checks PC 2 health before claiming a remote_wgp item; pauses remote slot cleanly if PC 2 is busy."""
    if srv is not None and getattr(srv, "dummy_render_mode", False):
        return True
    cfg = get_remote_wgp_config(root_dir)
    url = str(cfg.get("url") or "").strip()
    if not url:
        return True
    snap = probe_remote_wgp_health(url=url, timeout_s=1.8, root_dir=root_dir)
    if snap.get("online") and snap.get("busy"):
        aj = snap.get("active_job") if isinstance(snap.get("active_job"), dict) else {}
        desc = str(aj.get("output_filename") or aj.get("filename") or snap.get("active_job_id") or "external job")
        if srv is not None and hasattr(srv, "render_lock"):
            with srv.render_lock:
                fe = getattr(srv, "_session_failed_engines", None)
                if not isinstance(fe, set):
                    srv._session_failed_engines = set()
                srv._session_failed_engines.add("remote_wgp")
        if srv is not None and hasattr(srv, "broadcast_log"):
            srv.broadcast_log(f"[Studio UI Queue] [Remote GPU] PC 2 is busy ({desc}) — waiting instead of queuing duplicate.")
        return False
    if not snap.get("online"):
        err_txt = str(snap.get("error") or "unreachable")
        if srv is not None and hasattr(srv, "render_lock"):
            with srv.render_lock:
                fe = getattr(srv, "_session_failed_engines", None)
                if not isinstance(fe, set):
                    srv._session_failed_engines = set()
                srv._session_failed_engines.add("remote_wgp")
        if srv is not None and hasattr(srv, "broadcast_log"):
            srv.broadcast_log(f"[Studio UI Queue] [Remote GPU] PC 2 is offline ({err_txt}) — waiting until online.")
        return False
    return True


def cancel_remote_and_wake(srv=None, *, url: str = "", token: str = "") -> dict[str, Any]:
    """Cancels active PC 2 job, clears paused remote engine state, and wakes queued workers if active."""
    res = cancel_remote_active_job(url=url, token=token)
    if res.get("ok") and srv is not None:
        with srv.render_lock:
            fe = getattr(srv, "_session_failed_engines", None)
            if isinstance(fe, set):
                fe.discard("remote_wgp")
            curr_proj = srv.render_status.get("current_project") if getattr(srv, "queue_worker_active", False) else None
            wake_rem = bool(curr_proj and srv.enabled_engines.get("remote_wgp"))
        if hasattr(srv, "broadcast_log"):
            srv.broadcast_log(f"[Studio UI] Cancelled active Remote GPU job ({res.get('cancelled_job_id') or 'active'}).")
        if wake_rem and curr_proj and hasattr(srv, "wake_enabled_engine_workers"):
            srv.wake_enabled_engine_workers(srv, curr_proj)
    return res


def cancel_remote_active_job(url: str = "", token: str = "", root_dir: Path | None = None, timeout_s: float = 3.5) -> dict[str, Any]:
    """Cancels whatever job is currently running on PC 2 (supports /v1/jobs/cancel_active with /v1/health fallback)."""
    cfg = get_remote_wgp_config(root_dir, include_secret=True)
    eff_url = (url or cfg.get("url") or "").strip().rstrip("/")
    eff_tok = token if token else str(cfg.get("token") or "")
    if not eff_url:
        return {"ok": False, "error": "Remote GPU URL not configured"}
    hdrs = {"User-Agent": "AIMusicVideoStudio/1.0", "Content-Type": "application/json"}
    if eff_tok:
        hdrs["X-Worker-Token"] = eff_tok
    try:
        req = urllib.request.Request(f"{eff_url}/v1/jobs/cancel_active", data=b"{}", headers=hdrs, method="POST")
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            res = json.loads(resp.read().decode("utf-8", errors="replace"))
        probe_remote_wgp_health(url=eff_url, token=eff_tok, timeout_s=1.5, root_dir=root_dir)
        return {"ok": bool(res.get("ok")), **res}
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            return {"ok": False, "error": f"HTTP {exc.code}: {exc.reason}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    # Fallback for older PC 2 daemons without /v1/jobs/cancel_active
    h = probe_remote_wgp_health(url=eff_url, token=eff_tok, timeout_s=2.0, root_dir=root_dir)
    jid = str(h.get("active_job_id") or "").strip()
    if not jid:
        return {"ok": False, "cancelled_job_id": None}
    try:
        req2 = urllib.request.Request(f"{eff_url}/v1/jobs/{urllib.parse.quote(jid)}/cancel", data=b"{}", headers=hdrs, method="POST")
        with urllib.request.urlopen(req2, timeout=timeout_s) as resp2:
            res2 = json.loads(resp2.read().decode("utf-8", errors="replace"))
        return {"ok": bool(res2.get("ok")), "cancelled_job_id": jid}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _parse_res_wh(raw: Any) -> tuple[int, int]:
    parts = str(raw or "").lower().split("x", 1)
    if len(parts) == 2:
        try:
            return int(parts[0]), int(parts[1])
        except ValueError:
            pass
    return 0, 0


def is_item_eligible_for_remote_wgp(
    item: dict[str, Any],
    eff_backend: str,
    cfg: dict[str, Any] | None = None,
    health: dict[str, Any] | None = None,
    excluded_stems: set[str] | None = None,
) -> bool:
    """Returns True if remote_wgp may claim `item` (explicit override OR shared local work-stealing)."""
    cfg = cfg if cfg is not None else get_remote_wgp_config()
    if eff_backend == "remote_wgp":
        return True
    if eff_backend != "local" or not cfg.get("assist_local_queue", True):
        return False

    out_fn = str(item.get("output_filename") or "")
    if excluded_stems and out_fn and out_fn in excluded_stems:
        return False

    is_anchor = item.get("stage") == "anchor"
    max_w, max_h = cfg.get("max_width"), cfg.get("max_height")
    if (max_w or max_h) and not is_anchor:
        w, h = _parse_res_wh(item.get("resolution"))
        if max_w and w > int(max_w):
            return False
        if max_h and h > int(max_h):
            return False

    max_f = cfg.get("max_frames")
    if max_f and not is_anchor:
        frames = int(item.get("video_length") or item.get("frames") or 0)
        if frames <= 0 and item.get("duration"):
            frames = round(float(item.get("duration") or 0.0) * float(item.get("fps") or 24.0))
        if frames > int(max_f):
            return False

    if not is_anchor and not cfg.get("allow_spatial_upsampling", True):
        if str(item.get("spatial_upsampling") or "").strip():
            return False

    if not is_anchor and not cfg.get("allow_chained_refiners", True):
        if item.get("chained_ai_refiners") or item.get("_chained_ai_refiners"):
            return False

    if not is_anchor and not cfg.get("allow_two_pass_p2", True) and item.get("pass") == 2:
        return False

    if cfg.get("require_installed_models", False):
        h_snap = health if health is not None else get_cached_health()
        avail = _clean_available_models(h_snap.get("available_models"))
        mtype = str(item.get("model_type") or "")
        if avail and mtype and mtype not in avail:
            return False
    return True


def rank_remote_wgp_candidate(
    item: dict[str, Any],
    orig_idx: int,
    eff_backend: str,
    cfg: dict[str, Any] | None = None,
    health: dict[str, Any] | None = None,
) -> tuple:
    """Speed-aware pull ordering for PC 2 (RTX 3070):
    1. Explicit remote_wgp overrides first
    2. Matching currently loaded model on PC 2 (avoids weight reloads)
    3. Preferred stage order (default: anchors before scenes)
    4. Shortest clips first when prefer_shortest_first is enabled (prevents slow tail stragglers)
    """
    cfg = cfg if cfg is not None else get_remote_wgp_config()
    h_snap = health if health is not None else get_cached_health()
    is_explicit = 0 if eff_backend == "remote_wgp" else 1
    loaded = str(h_snap.get("loaded_model") or "")
    mtype = str(item.get("model_type") or "")
    model_miss = 0 if (loaded and mtype and mtype == loaded) else 1
    avail = _clean_available_models(h_snap.get("available_models"))
    install_miss = 0 if (not avail or not mtype or mtype in avail) else 1
    stage_key = "anchor" if item.get("stage") == "anchor" else "scene"
    pref = cfg.get("prefer_stages") or ["anchor", "scene"]
    stage_rank = pref.index(stage_key) if stage_key in pref else len(pref)
    if cfg.get("prefer_shortest_first", True):
        dur_key = float(item.get("duration") or 0.0) if item.get("duration") is not None else float(item.get("video_length") or 0)
    else:
        dur_key = 0.0
    return (is_explicit, model_miss, install_miss, stage_rank, dur_key, orig_idx)


def maybe_failover_remote_wgp_item(
    srv,
    proj_dir: Path,
    queue_file: Path,
    out_fn: str,
    next_task: dict[str, Any],
    code: int,
    fail_reason: str,
    fail_err: str,
) -> tuple[bool, bool]:
    """Handles CUDA OOM or remote offline failover for a shared local item claimed by remote_wgp.
    Returns (handled_failover, should_pause_remote_engine).
    """
    cfg = get_remote_wgp_config()
    if not cfg.get("fallback_to_local_on_oom", True):
        return False, True
    if str(next_task.get("backend_override") or "").strip().lower() == "remote_wgp":
        return False, True

    blob = f"{fail_reason} {fail_err}".lower()
    is_oom = any(m in blob for m in _REMOTE_OOM_MARKERS)
    is_offline = any(m in blob for m in _OFFLINE_MARKERS)
    is_busy = any(m in blob for m in _REMOTE_BUSY_MARKERS)
    if is_busy:
        try:
            probe_remote_wgp_health(timeout_s=1.8)
        except Exception:
            pass
    if not (is_oom or is_offline or is_busy):
        return False, True

    if is_oom:
        excl = getattr(srv, "_remote_wgp_excluded_stems", None)
        if not isinstance(excl, set):
            excl = set()
            srv._remote_wgp_excluded_stems = excl
        excl.add(out_fn)

    new_reason = "FALLBACK TO LOCAL (REMOTE OOM)" if is_oom else ("FALLBACK TO LOCAL (REMOTE BUSY)" if is_busy else "FALLBACK TO LOCAL (REMOTE OFFLINE)")
    try:
        from .server_engine_io import read_queue_json_locked, write_queue_json_locked
    except ImportError:
        from server_engine_io import read_queue_json_locked, write_queue_json_locked  # type: ignore

    with srv.queue_file_lock:
        cur_items = read_queue_json_locked(srv, queue_file)
        for it in cur_items:
            if it.get("output_filename") == out_fn:
                it.update({"status": "queued", "needs_render": True, "reason": new_reason})
                it.pop("active_backend", None)
                it.pop("error", None)
                break
        write_queue_json_locked(srv, queue_file, cur_items)

    if hasattr(srv, "broadcast_log"):
        srv.broadcast_log(f"[Studio UI Queue] [Remote GPU] Re-queued {out_fn} for Local GPU ({new_reason}).")
    return True, (is_offline or is_busy)


def handle_remote_slot_failure(
    srv, proj_dir: Path, queue_file: Path, out_fn: str, next_task: dict[str, Any], code: int, project_slug: str, wake_fn
) -> tuple[bool, bool]:
    """Reads remote_wgp failure summary, applies OOM/offline failover if eligible, and wakes local GPU."""
    try:
        from .server_engine_io import mark_task_failed_status, read_task_failure_summary
    except ImportError:
        from server_engine_io import mark_task_failed_status, read_task_failure_summary  # type: ignore
    fr, fe_txt = read_task_failure_summary(proj_dir, "remote_wgp", out_fn, code)
    fo_ok, fo_pause = maybe_failover_remote_wgp_item(srv, proj_dir, queue_file, out_fn, next_task, code, fr, fe_txt)
    if fo_ok:
        mark_task_failed_status(srv, proj_dir, "remote_wgp", out_fn, code)
        wake_fn(srv, project_slug)
        if fo_pause:
            with srv.render_lock:
                fe = getattr(srv, "_session_failed_engines", None)
                if not isinstance(fe, set):
                    srv._session_failed_engines = set()
                srv._session_failed_engines.add("remote_wgp")
        return True, fo_pause

    blob = f"{fr} {fe_txt}".lower()
    is_oom = any(m in blob for m in _REMOTE_OOM_MARKERS)
    is_offline_or_busy = any(m in blob for m in _OFFLINE_MARKERS) or any(m in blob for m in _REMOTE_BUSY_MARKERS)
    if is_oom and not is_offline_or_busy:
        excl = getattr(srv, "_remote_wgp_excluded_stems", None)
        if not isinstance(excl, set):
            excl = set()
            srv._remote_wgp_excluded_stems = excl
        excl.add(out_fn)
        mark_task_failed_status(srv, proj_dir, "remote_wgp", out_fn, code)
        if hasattr(srv, "broadcast_log"):
            srv.broadcast_log(f"[Studio UI Queue] [Remote GPU] {out_fn} exceeded Remote GPU VRAM; marked failed and continuing remaining Remote GPU jobs.")
        wake_fn(srv, project_slug)
        return False, False
    return False, True


_SETUP_WRAP_BAT = b'@echo off\r\ncall "%~dp0scripts\\setup_remote_wgp.bat" %*\r\n'
_START_WRAP_BAT = b'@echo off\r\ncall "%~dp0scripts\\start_remote_wgp_daemon.bat" %*\r\n'


def _collect_worker_pack_entries(
    *, include_token: bool = False, include_env: bool = True, root_dir: Path | None = None, token_override: str = "", url_override: str = ""
) -> list[tuple[str, bytes]]:
    """Builds the ordered `(rel_path, content_bytes)` list for PC 2 pack export and LAN updates."""
    repo = _resolved_repo_root(root_dir)
    cfg = get_remote_wgp_config(repo, include_secret=include_token)
    port = 7865
    try:
        parsed_u = urllib.parse.urlparse(str(url_override or cfg.get("url") or ""))
        if parsed_u.port:
            port = int(parsed_u.port)
    except Exception:
        pass
    src_list = _WORKER_PACK_FILES if include_env else _PUSH_UPDATE_FILES
    entries: list[tuple[str, bytes]] = []
    for rel in src_list:
        fp = repo / rel
        if fp.is_file():
            entries.append((rel, fp.read_bytes()))
    entries.extend([("setup_remote_wgp.bat", _SETUP_WRAP_BAT), ("start_remote_wgp.bat", _START_WRAP_BAT)])
    if include_env:
        tok = (token_override or str(cfg.get("token") or "")) if include_token else ""
        env_lines = [
            "# AIMusicVideoStudio PC 2 Remote Worker Configuration",
            f"REMOTE_WGP_PORT={port}",
            f"REMOTE_WGP_TOKEN={tok}" if tok else "# REMOTE_WGP_TOKEN=choose-any-shared-secret",
        ]
        env_bytes = ("\r\n".join(env_lines) + "\r\n").encode("utf-8")
        entries.append(("remote_wgp_worker.env.template", env_bytes))
        if tok:
            entries.append(("remote_wgp_worker.env", env_bytes))
    return entries


def build_remote_wgp_bundle_bytes(include_token: bool = False, root_dir: Path | None = None) -> tuple[bytes, list[str]]:
    """Packages a lightweight standalone PC 2 worker zip without cloning the full repo."""
    entries = _collect_worker_pack_entries(include_token=include_token, include_env=True, root_dir=root_dir)
    buf = io.BytesIO()
    prefix = "AIMusicVideoStudio_PC2_Worker"
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, data in entries:
            zf.writestr(f"{prefix}/{rel}", data)
    return buf.getvalue(), [rel for rel, _ in entries]


def export_remote_wgp_folder(
    dest_dir: str | Path = "", *, include_token: bool = True, token_override: str = "", url_override: str = "", root_dir: Path | None = None
) -> dict[str, Any]:
    """Writes the unpacked standalone PC 2 worker folder directly to disk (avoids browser AV zip blocks)."""
    pack_name = "AIMusicVideoStudio_PC2_Worker"
    if dest_dir and str(dest_dir).strip():
        target = Path(str(dest_dir).strip()).expanduser()
        if target.name != pack_name and (not target.exists() or any(target.iterdir())) and not (target / "work" / "remote_wgp_daemon.py").is_file():
            target = target / pack_name
    else:
        target = Path.home() / "Downloads" / pack_name
    target = target.resolve()
    entries = _collect_worker_pack_entries(
        include_token=include_token, include_env=True, root_dir=root_dir,
        token_override=token_override, url_override=url_override,
    )
    target.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    for rel, raw in entries:
        out_p = (target / rel).resolve()
        out_p.relative_to(target)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_bytes(raw)
        written.append(rel)
    return {"success": True, "path": str(target), "file_count": len(written), "files": written}


def push_remote_wgp_update(url: str = "", token: str = "", root_dir: Path | None = None, timeout_s: float = 15.0) -> dict[str, Any]:
    """Pushes verified daemon and launcher script updates over LAN HTTP to PC 2 `/v1/update`."""
    repo = _resolved_repo_root(root_dir)
    cfg = get_remote_wgp_config(repo, include_secret=True)
    eff_url = (url or cfg.get("url") or "").strip().rstrip("/")
    eff_tok = token if token else str(cfg.get("token") or "")
    if not eff_url:
        raise ValueError("Remote GPU URL is not configured")
    if not eff_tok:
        raise ValueError("Remote self-update requires a Shared Auth Token on both PC 1 and PC 2")

    entries = _collect_worker_pack_entries(include_token=False, include_env=False, root_dir=repo)
    files_payload = [
        {"path": rel, "content_b64": base64.b64encode(raw).decode("ascii"), "sha256": hashlib.sha256(raw).hexdigest()}
        for rel, raw in entries
    ]
    body = json.dumps({"files": files_payload, "restart": True}).encode("utf-8")
    req = urllib.request.Request(
        f"{eff_url}/v1/update",
        data=body,
        headers={"Content-Type": "application/json", "X-Worker-Token": eff_tok, "User-Agent": "AIMusicVideoStudio/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            res = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = (exc.read() or b"").decode("utf-8", errors="replace")
            err_body = str((json.loads(err_body) if err_body.strip().startswith("{") else {}).get("error") or err_body)
        except Exception:
            pass
        raise RuntimeError(err_body or f"HTTP {exc.code}: {exc.reason}") from exc
    return {
        "success": True,
        "updated": list(res.get("updated") or []),
        "daemon_sha256": str(res.get("daemon_sha256") or ""),
        "restarting": bool(res.get("restarting", False)),
    }


def handle_remote_wgp_get(handler, path: str, parsed) -> bool:
    if path == "/api/remote_wgp/bundle.zip":
        qs = urllib.parse.parse_qs(getattr(parsed, "query", "") or "")
        inc_tok = qs.get("include_token", ["0"])[0] in ("1", "true", "yes")
        data, _ = build_remote_wgp_bundle_bytes(include_token=inc_tok)
        handler.send_response(HTTPStatus.OK)
        handler.send_header("Content-Type", "application/zip")
        handler.send_header("Content-Disposition", 'attachment; filename="AIMusicVideoStudio_PC2_Worker.zip"')
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)
        return True
    if path not in ("/api/remote_wgp/config", "/api/remote_wgp/status"):
        return False
    cfg = get_remote_wgp_config()
    qs = urllib.parse.parse_qs(getattr(parsed, "query", "") or "")
    if path == "/api/remote_wgp/status" and qs.get("live", ["0"])[0] in ("1", "true", "yes") and cfg.get("url"):
        health = probe_remote_wgp_health(url=cfg["url"], timeout_s=2.0)
    elif path == "/api/remote_wgp/status":
        health = get_status_remote_health(max_age_s=2.5, refresh_async=True)
    else:
        health = get_cached_health()
    handler.send_json({"success": True, "config": cfg, "health": health})
    return True


def handle_remote_wgp_post(handler, path: str, body: dict | None) -> bool:
    body = body or {}
    if path == "/api/remote_wgp/config":
        try:
            cfg = save_remote_wgp_config(body)
        except Exception as exc:
            handler.send_error_json(str(exc), status=HTTPStatus.BAD_REQUEST)
            return True
        handler.send_json({"success": True, "config": cfg, "health": get_cached_health()})
        return True

    if path == "/api/remote_wgp/test":
        url = str(body.get("url") or "").strip()
        tok = str(body.get("token") or "").strip()
        health = probe_remote_wgp_health(url=url, token=tok, timeout_s=3.5)
        handler.send_json({"success": bool(health.get("online")), "health": health, "error": health.get("error", "")})
        return True

    if path == "/api/remote_wgp/export":
        dest = str(body.get("path") or "").strip()
        url = str(body.get("url") or "").strip()
        tok = str(body.get("token") or "").strip()
        inc_tok = bool(body.get("include_token", True))
        try:
            res = export_remote_wgp_folder(dest, include_token=inc_tok, token_override=tok, url_override=url)
            handler.send_json(res)
        except Exception as exc:
            handler.send_error_json(str(exc), status=HTTPStatus.BAD_REQUEST)
        return True

    if path == "/api/remote_wgp/update":
        url = str(body.get("url") or "").strip()
        tok = str(body.get("token") or "").strip()
        try:
            res = push_remote_wgp_update(url=url, token=tok)
            handler.send_json(res)
        except Exception as exc:
            handler.send_error_json(str(exc), status=HTTPStatus.BAD_REQUEST)
        return True

    if path == "/api/remote_wgp/cancel":
        try:
            from . import server as _srv_mod
        except ImportError:
            import server as _srv_mod  # type: ignore
        url = str(body.get("url") or "").strip()
        tok = str(body.get("token") or "").strip()
        res = cancel_remote_and_wake(_srv_mod, url=url, token=tok)
        handler.send_json({"success": bool(res.get("ok")), **res})
        return True

    return False
