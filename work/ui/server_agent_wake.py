"""Studio UI Opt-In Batch-End Wake Service & Per-Project Review Ledger."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

try:
    from server_security import resolve_config_in_project_safe, resolve_project_dir_safe
except ImportError:
    try:
        from work.ui.server_security import resolve_config_in_project_safe, resolve_project_dir_safe
    except ImportError:
        from ui.server_security import resolve_config_in_project_safe, resolve_project_dir_safe

_WAKE_LOCK = threading.RLock()
_WAKING_SLUGS: set[str] = set()

_AGENTAPI_FALLBACK_BAT = Path(r"C:\Users\bugbl\.gemini\antigravity\bin\agentapi.bat")
_AGY_FALLBACK_EXE = Path(r"C:\Users\bugbl\.gemini\bin\agy.exe")


def _fal_helpers():
    try:
        from pipeline.fal_catalog import (
            dpapi_decrypt_secret, dpapi_encrypt_secret, dpapi_is_supported,
            read_local_config, resolve_task_backend, write_local_config,
        )
    except ImportError:
        from work.pipeline.fal_catalog import (
            dpapi_decrypt_secret, dpapi_encrypt_secret, dpapi_is_supported,
            read_local_config, resolve_task_backend, write_local_config,
        )
    return dpapi_decrypt_secret, dpapi_encrypt_secret, dpapi_is_supported, read_local_config, resolve_task_backend, write_local_config


def _media_helpers():
    try:
        from pipeline.media_utils import atomic_write_json, locked_file_op
    except ImportError:
        from work.pipeline.media_utils import atomic_write_json, locked_file_op
    return atomic_write_json, locked_file_op


def _critique_mods():
    try:
        from pipeline import critique, critique_takes
        return critique, critique_takes
    except ImportError:
        from work.pipeline import critique, critique_takes
        return critique, critique_takes


def review_state_path(proj_dir: Path) -> Path:
    d = Path(proj_dir) / "work" / "critique"
    d.mkdir(parents=True, exist_ok=True)
    return d / "review_state.json"


def _default_review_state() -> dict[str, Any]:
    return {
        "version": 1,
        "unreviewed_takes": [],
        "reviewed": {},
        "scene_retries": {},
        "anchor_retries": {},
        "needs_human_review": {},
        "last_batch_wake_at": None,
    }


def load_review_state(proj_dir: Path) -> dict[str, Any]:
    p = review_state_path(proj_dir)
    if not p.is_file():
        return _default_review_state()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return _default_review_state()
        base = _default_review_state()
        base.update(raw)
        return base
    except Exception:
        return _default_review_state()


def save_review_state(proj_dir: Path, doc: dict[str, Any]) -> None:
    atomic_write_json, _ = _media_helpers()
    p = review_state_path(proj_dir)
    atomic_write_json(p, doc)


def resolve_project_retry_limits(proj_dir: Path | None, cfg_file: Path | None = None) -> dict[str, int]:
    """Reads per-project `project.auto_critique` retry caps (defaults: scene=2, anchor=3)."""
    limits = {"max_scene_retries": 2, "max_anchor_retries": 3}
    if not proj_dir or not Path(proj_dir).is_dir():
        return limits
    cf = cfg_file or resolve_config_in_project_safe(Path(proj_dir))
    if not cf or not cf.is_file():
        return limits
    try:
        data = json.loads(cf.read_text(encoding="utf-8"))
        ac = ((data.get("project") or {}).get("auto_critique") or {}) if isinstance(data, dict) else {}
        if isinstance(ac, dict):
            if ac.get("max_scene_retries") is not None:
                limits["max_scene_retries"] = max(0, min(20, int(ac["max_scene_retries"])))
            if ac.get("max_anchor_retries") is not None:
                limits["max_anchor_retries"] = max(0, min(20, int(ac["max_anchor_retries"])))
    except Exception:
        pass
    return limits


def _read_session_link() -> dict[str, Any]:
    dpapi_decrypt, _, _, read_local_config, _, _ = _fal_helpers()
    cfg = read_local_config(None)
    csrf = ""
    blob = str(cfg.get("agent_csrf_dpapi") or "").strip()
    if blob:
        try:
            csrf = dpapi_decrypt(blob).strip()
        except Exception:
            csrf = ""
    if not csrf:
        csrf = str(cfg.get("agent_csrf_plain") or "").strip()
    return {
        "enabled": bool(cfg.get("agent_wake_enabled", False)),
        "conversation_id": str(cfg.get("agent_conversation_id") or "").strip(),
        "ls_address": str(cfg.get("agent_ls_address") or "").strip(),
        "csrf_token": csrf,
        "state": str(cfg.get("agent_wake_state") or "unlinked"),
        "error": str(cfg.get("agent_wake_error") or ""),
        "armed_at": cfg.get("agent_armed_at"),
        "last_wake_at": cfg.get("agent_last_wake_at"),
        "last_wake_project": cfg.get("agent_last_wake_project"),
    }


def _compute_display_state(link: dict[str, Any]) -> str:
    has_creds = bool(link["conversation_id"] and link["ls_address"] and link["csrf_token"])
    if not link["enabled"]:
        return "disabled"
    if link["state"] == "needs_rearm":
        return "needs_rearm"
    if has_creds:
        return link["state"] if link["state"] in ("waking", "armed") else "armed"
    return "unlinked"


def sanitize_wake_status(proj_dir: Path | None = None, slug: str | None = None) -> dict[str, Any]:
    """Returns UI-safe wake status and project retry state (never exposes CSRF secrets)."""
    link = _read_session_link()
    cid = link["conversation_id"]
    out: dict[str, Any] = {
        "success": True,
        "enabled": bool(link["enabled"]),
        "state": _compute_display_state(link),
        "linked": bool(cid and link["ls_address"] and link["csrf_token"]),
        "conversation_id_tail": cid[-8:] if len(cid) >= 8 else cid,
        "ls_address": link["ls_address"],
        "error": link["error"],
        "armed_at": link["armed_at"],
        "last_wake_at": link["last_wake_at"],
        "last_wake_project": link["last_wake_project"],
        "limits": resolve_project_retry_limits(proj_dir),
    }
    if proj_dir and Path(proj_dir).is_dir():
        rs = load_review_state(Path(proj_dir))
        out["slug"] = slug or Path(proj_dir).name
        out["pending_count"] = len(rs.get("unreviewed_takes") or [])
        out["pending_takes"] = list(rs.get("unreviewed_takes") or [])
        out["scene_retries"] = dict(rs.get("scene_retries") or {})
        out["anchor_retries"] = dict(rs.get("anchor_retries") or {})
        out["needs_human_review"] = dict(rs.get("needs_human_review") or {})
        out["last_batch_wake_at"] = rs.get("last_batch_wake_at")
    return out


def _broadcast_wake_state(srv: Any, proj_dir: Path | None = None, slug: str | None = None) -> dict[str, Any]:
    payload = sanitize_wake_status(proj_dir=proj_dir, slug=slug)
    if srv is not None and callable(getattr(srv, "broadcast_log", None)):
        srv.broadcast_log(f"[AGENT_WAKE_STATE] {json.dumps(payload)}", project_slug=slug)
    return payload


def save_wake_arm(
    srv: Any, *, conversation_id: str, ls_address: str, csrf_token: str, proj_dir: Path | None = None, slug: str | None = None,
) -> dict[str, Any]:
    """Persists session coordinates safely (CSRF encrypted via DPAPI on Windows)."""
    _, dpapi_encrypt, dpapi_is_supported, _, _, write_local_config = _fal_helpers()
    cid = str(conversation_id or "").strip()
    lsa = str(ls_address or "").strip()
    csrf = str(csrf_token or "").strip()
    if not cid or not lsa or not csrf:
        raise ValueError("conversation_id, ls_address, and csrf_token are required to arm session wake.")
    updates: dict[str, Any] = {
        "agent_conversation_id": cid,
        "agent_ls_address": lsa,
        "agent_armed_at": round(time.time(), 3),
        "agent_wake_state": "armed",
        "agent_wake_error": "",
    }
    removes: list[str] = []
    if dpapi_is_supported():
        updates["agent_csrf_dpapi"] = dpapi_encrypt(csrf)
        removes.append("agent_csrf_plain")
    else:
        updates["agent_csrf_plain"] = csrf
        removes.append("agent_csrf_dpapi")
    with _WAKE_LOCK:
        write_local_config(updates, remove_keys=removes, root_dir=None)
    return _broadcast_wake_state(srv, proj_dir=proj_dir, slug=slug)


def set_wake_enabled(srv: Any, enabled: bool, proj_dir: Path | None = None, slug: str | None = None) -> dict[str, Any]:
    _, _, _, _, _, write_local_config = _fal_helpers()
    with _WAKE_LOCK:
        link = _read_session_link()
        has_creds = bool(link["conversation_id"] and link["ls_address"] and link["csrf_token"])
        next_st = ("armed" if has_creds else "unlinked") if enabled else "disabled"
        write_local_config(
            {"agent_wake_enabled": bool(enabled), "agent_wake_state": next_st, "agent_wake_error": "" if enabled else link["error"]},
            root_dir=None,
        )
    return _broadcast_wake_state(srv, proj_dir=proj_dir, slug=slug)


def disarm_wake(srv: Any, proj_dir: Path | None = None, slug: str | None = None) -> dict[str, Any]:
    _, _, _, _, _, write_local_config = _fal_helpers()
    with _WAKE_LOCK:
        write_local_config(
            {"agent_wake_enabled": False, "agent_wake_state": "unlinked", "agent_wake_error": ""},
            remove_keys=["agent_conversation_id", "agent_ls_address", "agent_csrf_dpapi", "agent_csrf_plain"],
            root_dir=None,
        )
    return _broadcast_wake_state(srv, proj_dir=proj_dir, slug=slug)


def record_completed_local_take(
    srv: Any,
    proj_dir: Path,
    slug: str,
    *,
    kind: str = "scene",
    target_id: str = "",
    take_id: str = "",
    out_name: str = "",
    backend: str = "local",
) -> bool:
    """Appends a newly finished local take into `review_state.json`; ignores non-local backends."""
    if str(backend or "local").strip().lower() not in ("", "local"):
        return False
    tid_u = str(target_id or "").strip().upper()
    if not tid_u:
        return False
    _, locked_file_op = _media_helpers()
    rp = review_state_path(proj_dir)
    with _WAKE_LOCK, locked_file_op(rp.with_suffix(".lock")):
        rs = load_review_state(proj_dir)
        pending = list(rs.get("unreviewed_takes") or [])
        key_id = str(take_id or out_name or "").strip()
        if any(
            isinstance(x, dict) and x.get("kind") == kind and x.get("id") == tid_u and str(x.get("take_id") or x.get("out_name") or "") == key_id
            for x in pending
        ):
            return False
        pending.append({
            "kind": kind,
            "id": tid_u,
            "take_id": str(take_id or "").strip(),
            "out_name": str(out_name or "").strip(),
            "backend": "local",
            "completed_at": round(time.time(), 3),
        })
        rs["unreviewed_takes"] = pending
        save_review_state(proj_dir, rs)
    _broadcast_wake_state(srv, proj_dir=proj_dir, slug=slug)
    return True


def mark_takes_reviewed(proj_dir: Path, items: list[dict], *, srv: Any = None, slug: str = "") -> dict[str, Any]:
    """Marks batch items as ok/retrying/escalated in `review_state.json` and updates retry counts."""
    _, locked_file_op = _media_helpers()
    rp = review_state_path(proj_dir)
    limits = resolve_project_retry_limits(proj_dir)
    with _WAKE_LOCK, locked_file_op(rp.with_suffix(".lock")):
        rs = load_review_state(proj_dir)
        pending = list(rs.get("unreviewed_takes") or [])
        reviewed = dict(rs.get("reviewed") or {})
        sc_retries = dict(rs.get("scene_retries") or {})
        anc_retries = dict(rs.get("anchor_retries") or {})
        needs_hr = dict(rs.get("needs_human_review") or {})
        now = round(time.time(), 3)

        handled: set[tuple[str, str, str]] = set()
        for it in items or []:
            if not isinstance(it, dict):
                continue
            kind = str(it.get("kind") or "scene").strip().lower()
            tid_u = str(it.get("id") or "").strip().upper()
            take_id = str(it.get("take_id") or "").strip()
            status = str(it.get("status") or "ok").strip().lower()
            if not tid_u:
                continue
            handled.add((kind, tid_u, take_id))
            rev_key = f"{kind}:{tid_u}:{take_id or 'latest'}"
            reviewed[rev_key] = {"status": status, "reason": str(it.get("reason") or ""), "reviewed_at": now}
            rmap = anc_retries if kind == "anchor" else sc_retries
            cap = limits["max_anchor_retries"] if kind == "anchor" else limits["max_scene_retries"]
            if it.get("increment_retry") or status == "retrying":
                rmap[tid_u] = int(rmap.get(tid_u) or 0) + 1
            if status == "ok":
                needs_hr.pop(f"{kind}:{tid_u}", None)
            elif status == "escalated" or int(rmap.get(tid_u) or 0) >= cap:
                needs_hr[f"{kind}:{tid_u}"] = str(it.get("reason") or f"Reached retry limit ({cap})")

        if not items:
            pending = []
        else:
            all_ids = {(k, i) for k, i, _ in handled}
            pending = [
                p for p in pending
                if (p.get("kind"), p.get("id"), str(p.get("take_id") or "")) not in handled
                and not (any(k == p.get("kind") and i == p.get("id") and not t for k, i, t in handled))
                and (p.get("kind"), p.get("id")) not in all_ids
            ]

        rs["unreviewed_takes"] = pending
        rs["reviewed"] = reviewed
        rs["scene_retries"] = sc_retries
        rs["anchor_retries"] = anc_retries
        rs["needs_human_review"] = needs_hr
        save_review_state(proj_dir, rs)
    return _broadcast_wake_state(srv, proj_dir=proj_dir, slug=slug)


def _find_agentapi_cmd() -> list[str]:
    # Prefer native `agy.exe agentapi` over `.bat` so Windows cmd.exe `%*` never mangles JSON quotes or `&`.
    agy_bin = shutil.which("agy")
    if agy_bin and Path(agy_bin).suffix.lower() in (".exe", ""):
        return [agy_bin, "agentapi"]
    if _AGY_FALLBACK_EXE.is_file():
        return [str(_AGY_FALLBACK_EXE), "agentapi"]
    found = shutil.which("agentapi") or shutil.which("agentapi.bat")
    if found:
        if Path(found).suffix.lower() in (".bat", ".cmd"):
            sib = Path(found).resolve().parent.parent / "bin" / "agy.exe"
            if sib.is_file():
                return [str(sib), "agentapi"]
        return [found]
    if _AGENTAPI_FALLBACK_BAT.is_file():
        return [str(_AGENTAPI_FALLBACK_BAT)]
    raise FileNotFoundError("agentapi executable not found")


def _send_via_agentapi(conversation_id: str, ls_address: str, csrf_token: str, message: str) -> None:
    cmd_base = _find_agentapi_cmd()
    env = dict(os.environ, ANTIGRAVITY_LS_ADDRESS=ls_address, ANTIGRAVITY_CSRF_TOKEN=csrf_token)
    meta_res = subprocess.run(
        [*cmd_base, "get-conversation-metadata", conversation_id],
        env=env, capture_output=True, text=True, timeout=15,
    )
    if meta_res.returncode != 0:
        err_s = (meta_res.stderr or meta_res.stdout or "LS unavailable").strip()[:200]
        raise RuntimeError(f"LS unreachable: {err_s}")
    send_res = subprocess.run(
        [*cmd_base, "send-message", conversation_id, message],
        env=env, capture_output=True, text=True, timeout=20,
    )
    if send_res.returncode != 0:
        err_s = (send_res.stderr or send_res.stdout or "send-message failed").strip()[:200]
        raise RuntimeError(f"send-message failed: {err_s}")


def _build_wake_digest(ctx: Any, proj_dir: Path, slug: str, rs: dict[str, Any]) -> str:
    critique, ct = _critique_mods()
    limits = resolve_project_retry_limits(proj_dir, cfg_file=getattr(ctx, "config_file", None))
    smap = {str(s.get("id") or "").upper(): s for s in (getattr(ctx, "scenes", None) or []) if isinstance(s, dict)}
    items_summary: list[dict[str, Any]] = []
    anchors_doc = critique.load_anchors_critique(ctx) if ctx is not None else {}

    for entry in rs.get("unreviewed_takes") or []:
        if not isinstance(entry, dict):
            continue
        kind = str(entry.get("kind") or "scene")
        tid_u = str(entry.get("id") or "").upper()
        take_id = str(entry.get("take_id") or "").strip()
        if kind == "scene":
            doc = critique.load_scene_critique(ctx, tid_u) if ctx is not None else None
            t_rec = ct.get_take_entry(doc, take_id or None, same_key_fn=critique.same_take_key) or doc
            summ = critique.summarize(t_rec) if t_rec else {"state": "none"}
            issues = [
                {"sev": i.get("sev"), "code": i.get("code"), "t0": i.get("t0"), "msg": i.get("msg")}
                for i in (((t_rec or {}).get("tier0") or {}).get("issues") or [])
            ] + [
                {"sev": "vlm", "q": c.get("q"), "p_yes": c.get("p_yes"), "frame_ts": c.get("frame_ts")}
                for c in (((t_rec or {}).get("tier1") or {}).get("checks") or [])
                if not c.get("passed", True)
            ]
            strip_p = ct.review_strip_path(ctx, tid_u, take_key=(t_rec or {}).get("take_key"), take_id=take_id) if ctx is not None else None
            clip_p = None
            if ctx is not None and tid_u in smap:
                clip_p, _, _ = critique.resolve_scene_clip(ctx, smap[tid_u], take_id=take_id or None)
            items_summary.append({
                "kind": "scene", "id": tid_u, "take_id": take_id,
                "state": summ.get("state", "none"), "issues": issues[:8],
                "retries_used": int((rs.get("scene_retries") or {}).get(tid_u) or 0),
                "retry_limit": limits["max_scene_retries"],
                "strip_path": str(strip_p) if (strip_p and strip_p.is_file()) else "",
                "clip_path": str(clip_p) if (clip_p and clip_p.is_file()) else "",
            })
        else:
            anc = ((anchors_doc or {}).get("anchors") or {}).get(tid_u) or {}
            items_summary.append({
                "kind": "anchor", "id": tid_u, "take_id": take_id,
                "status": anc.get("status", "unknown"),
                "retries_used": int((rs.get("anchor_retries") or {}).get(tid_u) or 0),
                "retry_limit": limits["max_anchor_retries"],
            })

    payload = {
        "project": slug,
        "limits": limits,
        "unreviewed_count": len(items_summary),
        "new_takes": items_summary,
        "instructions": (
            "Inspect each new local take (read_file on strip_path and clip_path where motion/sync/prompt fidelity matters). "
            "Promote clean takes via studio_api.py activate-take; fix & re-queue failed LOCAL scenes/anchors strictly within retry limits "
            "(never touch fal/minimax/external); call studio_api.py mark-reviewed, start local queue if edits were queued, then finish turn."
        ),
    }
    return f"MVG_BATCH_QA_WAKE {json.dumps(payload, separators=(',', ':'))}"


def maybe_wake_after_batch(srv: Any, proj_dir_or_slug: Path | str, slug: str | None = None) -> dict[str, Any]:
    """Checks idle guards and wakes linked VS Code conversation once per completed batch of local takes."""
    if "unittest" in sys.modules and not getattr(srv, "_allow_agent_wake_in_tests", False):
        return {"woken": False, "reason": "skipped_in_tests"}
    proj_dir = Path(proj_dir_or_slug) if isinstance(proj_dir_or_slug, Path) else (Path(srv.PROJECTS_DIR) / str(proj_dir_or_slug))
    eff_slug = slug or proj_dir.name
    with _WAKE_LOCK:
        if eff_slug in _WAKING_SLUGS:
            return {"woken": False, "reason": "already_waking"}
        _WAKING_SLUGS.add(eff_slug)
    try:
        link = _read_session_link()
        if not link["enabled"]:
            return {"woken": False, "reason": "disabled"}
        if not (link["conversation_id"] and link["ls_address"] and link["csrf_token"]):
            _, _, _, _, _, write_local_config = _fal_helpers()
            write_local_config({"agent_wake_state": "unlinked"}, root_dir=None)
            _broadcast_wake_state(srv, proj_dir=proj_dir, slug=eff_slug)
            return {"woken": False, "reason": "unlinked"}

        try:
            from server_critique import _has_local_queued_work, _vlm_busy, is_local_gpu_rendering
        except ImportError:
            try:
                from work.ui.server_critique import _has_local_queued_work, _vlm_busy, is_local_gpu_rendering
            except ImportError:
                from ui.server_critique import _has_local_queued_work, _vlm_busy, is_local_gpu_rendering

        if (
            getattr(srv, "queue_worker_active", False)
            or getattr(srv, "stitch_in_progress", False)
            or is_local_gpu_rendering(srv)
            or _has_local_queued_work(srv, proj_dir)
            or _vlm_busy
        ):
            return {"woken": False, "reason": "local_busy"}

        rs = load_review_state(proj_dir)
        pending_list = rs.get("unreviewed_takes") or []
        if not pending_list:
            return {"woken": False, "reason": "no_unreviewed_takes"}
        max_take_ts = max(float(x.get("completed_at") or 0.0) for x in pending_list if isinstance(x, dict))
        last_wake_ts = float(rs.get("last_batch_wake_at") or 0.0)
        if last_wake_ts > 0.0 and max_take_ts <= last_wake_ts and link["state"] != "needs_rearm":
            return {"woken": False, "reason": "already_woken_for_batch"}

        cfg_f = resolve_config_in_project_safe(proj_dir)
        ctx = srv.ProjectContext(cfg_f) if (cfg_f and getattr(srv, "ProjectContext", None)) else None
        msg = _build_wake_digest(ctx, proj_dir, eff_slug, rs)

        _, _, _, _, _, write_local_config = _fal_helpers()
        sender = getattr(srv, "_agent_wake_sender", None) or _send_via_agentapi
        write_local_config({"agent_wake_state": "waking"}, root_dir=None)
        _broadcast_wake_state(srv, proj_dir=proj_dir, slug=eff_slug)
        try:
            sender(link["conversation_id"], link["ls_address"], link["csrf_token"], msg)
        except Exception as exc:
            write_local_config({"agent_wake_state": "needs_rearm", "agent_wake_error": str(exc)[:220]}, root_dir=None)
            _broadcast_wake_state(srv, proj_dir=proj_dir, slug=eff_slug)
            return {"woken": False, "reason": "needs_rearm", "error": str(exc)}

        now = round(time.time(), 3)
        write_local_config(
            {"agent_wake_state": "armed", "agent_wake_error": "", "agent_last_wake_at": now, "agent_last_wake_project": eff_slug},
            root_dir=None,
        )
        _, locked_file_op = _media_helpers()
        rp = review_state_path(proj_dir)
        with _WAKE_LOCK, locked_file_op(rp.with_suffix(".lock")):
            rs_cur = load_review_state(proj_dir)
            rs_cur["last_batch_wake_at"] = now
            save_review_state(proj_dir, rs_cur)
        _broadcast_wake_state(srv, proj_dir=proj_dir, slug=eff_slug)
        return {"woken": True, "count": len(rs.get("unreviewed_takes") or [])}
    finally:
        with _WAKE_LOCK:
            _WAKING_SLUGS.discard(eff_slug)


def handle_agent_wake_get(handler, srv, path: str, parsed) -> bool:
    if path != "/api/agent/wake":
        return False
    slug = parse_qs(parsed.query).get("slug", [None])[0]
    proj_dir = None
    if slug:
        proj_dir = resolve_project_dir_safe(srv.PROJECTS_DIR, slug)
        if proj_dir is None or not proj_dir.is_dir():
            handler.send_error_json(f"Project '{slug}' not found", status=HTTPStatus.NOT_FOUND)
            return True
    handler.send_json(sanitize_wake_status(proj_dir=proj_dir, slug=slug))
    return True


def handle_agent_wake_post(handler, srv, path: str, body: dict | None) -> bool:
    if not path.startswith("/api/agent/wake/"):
        return False
    action = path[len("/api/agent/wake/"):].strip("/")
    b = body or {}
    slug = str(b.get("slug") or "").strip() or None
    proj_dir = None
    if slug:
        proj_dir = resolve_project_dir_safe(srv.PROJECTS_DIR, slug)
        if proj_dir is None or not proj_dir.is_dir():
            handler.send_error_json(f"Project '{slug}' not found", status=HTTPStatus.NOT_FOUND)
            return True

    if action == "toggle":
        handler.send_json(set_wake_enabled(srv, bool(b.get("enabled", False)), proj_dir=proj_dir, slug=slug))
        return True
    if action == "arm":
        try:
            res = save_wake_arm(
                srv,
                conversation_id=str(b.get("conversation_id") or ""),
                ls_address=str(b.get("ls_address") or ""),
                csrf_token=str(b.get("csrf_token") or ""),
                proj_dir=proj_dir,
                slug=slug,
            )
            handler.send_json(res)
        except Exception as exc:
            handler.send_error_json(str(exc), status=HTTPStatus.BAD_REQUEST)
        return True
    if action == "disarm":
        handler.send_json(disarm_wake(srv, proj_dir=proj_dir, slug=slug))
        return True
    if action == "mark-reviewed":
        if not proj_dir:
            handler.send_error_json("slug is required for mark-reviewed", status=HTTPStatus.BAD_REQUEST)
            return True
        handler.send_json(mark_takes_reviewed(proj_dir, list(b.get("items") or []), srv=srv, slug=slug or proj_dir.name))
        return True
    return False
