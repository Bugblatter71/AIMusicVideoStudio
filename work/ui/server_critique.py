"""Studio HTTP endpoints, done-queue badges, and auto post-render hooks for render critique."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

try:
    from server_security import resolve_project_dir_safe
except ImportError:
    try:
        from work.ui.server_security import resolve_project_dir_safe
    except ImportError:
        from ui.server_security import resolve_project_dir_safe

_vlm_lock = threading.Lock()
_vlm_ctrl_lock = threading.Lock()
_vlm_busy = False
_vlm_rerun_requested = False
_vlm_running_sids: set[str] = set()
_pending_take_ids: dict[tuple[str, str], str] = {}
_last_auto_vlm_kick: dict[str, float] = {}
_auto_vlm_cooldown_until: dict[str, float] = {}
_auto_vlm_retry_timers: dict[str, threading.Timer] = {}
_critique_exec_lock = threading.Lock()
_VLM_LABEL_CACHE: str | None = None


def _wake_mod():
    try:
        from . import server_agent_wake
        return server_agent_wake
    except ImportError:
        try:
            from work.ui import server_agent_wake
            return server_agent_wake
        except ImportError:
            try:
                import server_agent_wake
                return server_agent_wake
            except ImportError:
                return None


def _detect_vlm_label(wgp_root: Path | None = None, vlm_mod: Any = None) -> str:
    global _VLM_LABEL_CACHE
    if _VLM_LABEL_CACHE is not None:
        return _VLM_LABEL_CACHE
    lbl = "Qwen3-VL-4B"
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
            text=True, timeout=2, stderr=subprocess.DEVNULL,
        ).strip().splitlines()[0]
        gb = int(out) / 1024.0
        if wgp_root is not None and vlm_mod is not None:
            fld, _ = vlm_mod.select_vlm_spec(wgp_root, total_vram_gb=gb)
            lbl = "Qwen3-VL-8B" if "8B" in fld else "Qwen3-VL-4B"
        elif gb >= 13.5:
            lbl = "Qwen3-VL-8B"
    except Exception:
        pass
    _VLM_LABEL_CACHE = lbl
    return lbl


def _collect_issue_briefs(ctx: Any) -> dict[str, list[dict]]:
    """Reads short issue summaries from cached critique JSONs for flagged scenes (<2ms)."""
    critique, _ = _import_critique()
    cdir = critique.critique_dir(ctx)
    out: dict[str, list[dict]] = {}
    for p in sorted(cdir.glob("*.json")):
        if p.name in ("anchors.json", "review_state.json"):
            continue
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if d.get("error"):
            continue
        sid = str(d.get("scene_id") or p.stem).upper()
        brief: list[dict] = []
        for i in ((d.get("tier0") or {}).get("issues") or []):
            if i.get("sev") in ("high", "med"):
                brief.append({"sev": i["sev"], "code": i.get("code"), "t0": i.get("t0"), "chunk": i.get("chunk"), "msg": i.get("msg")})
        for c in ((d.get("tier1") or {}).get("checks") or []):
            if not c.get("passed", True):
                conf = float(c["confidence"]) if c.get("confidence") is not None else (max(float(c["p_yes"]), 1.0 - float(c["p_yes"])) if c.get("p_yes") is not None else 1.0)
                if conf >= 0.60:
                    brief.append({"sev": "high" if conf >= 0.75 else "med", "code": "vlm", "msg": c.get("q"), "p_yes": c.get("p_yes")})
        if brief:
            out[sid] = brief[:4]
    return out


def get_vlm_queue_items(srv: Any, slug: str, ctx: Any = None) -> list[dict]:
    """Returns pending and actively running Tier 1 VLM checks formatted as queue rows."""
    proj_dir = resolve_project_dir_safe(srv.PROJECTS_DIR, slug)
    if proj_dir is None or not proj_dir.is_dir():
        return []
    critique, vlm_mod = _import_critique()
    if ctx is None:
        try:
            from .server_security import resolve_config_in_project_safe
        except ImportError:
            from server_security import resolve_config_in_project_safe
        cfg_f = resolve_config_in_project_safe(proj_dir)
        if cfg_f is None:
            return []
        ctx = _load_ctx(srv, cfg_f)
    wgp_root = vlm_mod.find_wgp_root(ctx)
    if not vlm_mod.find_wgp_python(wgp_root):
        return []
    chars = getattr(ctx, "characters", None) or {}
    gpu_busy = is_local_gpu_rendering(srv)
    vlm_lbl = _detect_vlm_label(wgp_root=wgp_root, vlm_mod=vlm_mod)
    cdir = critique.critique_dir(ctx)
    items: list[dict] = []
    for sc in (ctx.scenes or []):
        sid = str(sc.get("id") or "").upper()
        if not sid:
            continue
        p = cdir / f"{sid}.json"
        if not p.is_file():
            continue
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if d.get("error"):
            continue
        pref_tid = _pending_take_ids.get((slug, sid)) or str(d.get("latest_take_id") or "").strip() or None
        try:
            from pipeline.critique_takes import get_take_entry, take_id_from_key
        except ImportError:
            from work.pipeline.critique_takes import get_take_entry, take_id_from_key
        target_rec = get_take_entry(d, pref_tid, same_key_fn=critique.same_take_key) or d
        is_running = sid in _vlm_running_sids
        is_pending = bool(target_rec.get("tier1_pending") and not target_rec.get("tier1"))
        if not is_running and not is_pending:
            continue
        if not is_running:
            eff_tid = pref_tid or take_id_from_key(target_rec.get("take_key")) or None
            _, tgt_key, _ = critique.resolve_scene_clip(ctx, sc, take_id=eff_tid)
            if not tgt_key or not critique.same_take_key(target_rec.get("take_key"), tgt_key):
                continue
        checks = vlm_mod.build_scene_checklist(sc, chars)
        if not checks:
            continue
        items.append({
            "id": f"vlm:{sid}",
            "output_filename": f"{sid}_VLM_Critique",
            "filename": f"{sid} Critique (VLM · {len(checks)} chk)",
            "scene_id": sid,
            "stage": "critique",
            "backend": "local",
            "model_type": vlm_lbl,
            "checks_count": len(checks),
            "duration": round(max(0.0, float(sc.get("end", 0)) - float(sc.get("start", 0))), 2),
            "estimated_seconds": 6 if items else 20,
            "estimated_str": "6s" if is_running else ("~6s" if items else "~20s"),
            "status": "rendering" if is_running else "queued",
            "needs_render": True,
            "reason": "RUNNING LOCAL VLM CHECKLIST (GPU IDLE)" if is_running else ("WAITING FOR IDLE GPU (TIER 1 VLM)" if gpu_busy else "QUEUED (AUTO VLM ON IDLE GPU)"),
            "critique": critique.summarize(target_rec),
        })
    items.sort(key=lambda x: (0 if x["status"] == "rendering" else 1, x["scene_id"]))
    return items


def _import_critique():
    try:
        from pipeline import critique, critique_vlm
        return critique, critique_vlm
    except ImportError:
        from work.pipeline import critique, critique_vlm
        return critique, critique_vlm


def is_local_gpu_rendering(srv: Any) -> bool:
    """True when any local GPU render or ad-hoc task is actively using the GPU."""
    if getattr(srv, "render_daemon_url", ""):
        try:
            try: from . import render_client as rc
            except ImportError: import render_client as rc
            rem_busy = rc.is_local_gpu_busy(srv)
            if rem_busy is not None:
                return bool(rem_busy)
        except Exception:
            pass
    lock = getattr(srv, "render_lock", None)
    def _check() -> bool:
        if getattr(srv, "local_adhoc_busy", False):
            return True
        ew = getattr(srv, "engine_workers", None) or {}
        if (ew.get("local") or {}).get("running"):
            return True
        slots = (getattr(srv, "engine_slots", None) or {}).get("local") or {}
        if any(isinstance(s, dict) and s.get("running") for s in slots.values()):
            return True
        proc = getattr(srv, "active_process", None)
        if proc is not None and callable(getattr(proc, "poll", None)) and proc.poll() is None:
            if not any((ew.get(k) or {}).get("running") for k in ("fal", "minimax")):
                return True
        return False
    if lock is not None:
        with lock:
            return _check()
    return _check()


def _load_ctx(srv: Any, cfg_file: Path):
    return srv.ProjectContext(cfg_file)


def _anchor_badge(entry: dict | None) -> dict:
    if not entry:
        return {"state": "none"}
    if entry.get("status") == "missing":
        return {"state": "bad", "high": 1, "med": 0, "low": 0, "vlm": False}
    issues = list(((entry.get("tier0") or {}).get("issues")) or entry.get("issues") or [])
    t1 = entry.get("tier1") or {}
    failed = [c for c in (t1.get("checks") or []) if not c.get("passed", True)]
    hi = sum(1 for i in issues if i.get("sev") == "high") + len(failed)
    med = sum(1 for i in issues if i.get("sev") == "med")
    low = sum(1 for i in issues if i.get("sev") == "low")
    return {"state": "bad" if hi else ("warn" if med else "ok"), "high": hi, "med": med, "low": low, "vlm": bool(t1)}


def attach_critique_badges(srv: Any, slug: str, *item_lists: list[dict] | None) -> None:
    """Enriches queue / done_queue items in place with cached critique badges (<2ms disk read)."""
    proj_dir = resolve_project_dir_safe(srv.PROJECTS_DIR, slug)
    if proj_dir is None or not proj_dir.is_dir():
        return
    critique, _ = _import_critique()
    scenes_map = critique.summarize_all_scenes(proj_dir)
    anchors_doc: dict | None = None
    ap = proj_dir / "work" / "critique" / "anchors.json"
    if ap.is_file():
        try:
            anchors_doc = json.loads(ap.read_text(encoding="utf-8"))
        except Exception:
            anchors_doc = None
    anchors_map = (anchors_doc or {}).get("anchors") or {}

    for lst in item_lists:
        if not isinstance(lst, list):
            continue
        for it in lst:
            if not isinstance(it, dict):
                continue
            if it.get("stage") == "anchor" or str(it.get("filename") or "").lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
                aid = critique.anchor_id_from_cfg(it.get("anchor_id") or it.get("output_filename") or it.get("filename"))
                if aid and aid in anchors_map:
                    it["critique"] = _anchor_badge(anchors_map[aid])
            elif it.get("status") == "completed":
                sid = str(it.get("scene_id") or srv.derive_scene_id(it.get("output_filename") or it.get("filename") or "")).upper()
                badge = scenes_map.get(sid) if sid else None
                if badge:
                    it_tid = str(it.get("take_id") or "").strip()
                    c_tid = str(badge.get("take_key") or "").split(":", 1)[0]
                    it_stem = Path(str(it.get("filename") or "")).stem.split("__", 1)[0]
                    c_stem = Path(str(badge.get("clip") or "")).stem.split("__", 1)[0]
                    matched = (it_tid == c_tid) if (it_tid and c_tid.startswith("take_")) else (not c_stem or not it_stem or it_stem == c_stem)
                    if matched:
                        it["critique"] = badge


def _has_local_queued_work(srv: Any, proj_dir: Path) -> bool:
    """True only while queue runner is active and more local GPU jobs are queued/rendering."""
    if not getattr(srv, "queue_worker_active", False):
        return False
    ew = getattr(srv, "enabled_engines", None) or {}
    if not ew.get("local", True):
        return False
    qf = proj_dir / "work" / "jobs" / "v3_queue.json"
    if not qf.is_file():
        return False
    try:
        raw = json.loads(qf.read_text(encoding="utf-8"))
        items = raw if isinstance(raw, list) else (raw.get("queue", []) if isinstance(raw, dict) else [])
        for it in items:
            if not isinstance(it, dict) or it.get("status") not in ("queued", "rendering"):
                continue
            be = str(it.get("backend_override") or it.get("backend") or "local").lower()
            if be not in ("fal", "minimax"):
                return True
    except Exception:
        pass
    return False


def _external_gpu_busy() -> bool:
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits"],
            text=True, timeout=2, stderr=subprocess.DEVNULL,
        ).strip().splitlines()[0]
        return int(out) >= 40
    except Exception:
        return False


def _should_auto_run_vlm(srv: Any, ctx: Any, proj_dir: Path) -> bool:
    if getattr(srv, "dummy_render_mode", False) or os.environ.get("MVG_AUTO_VLM", "1") == "0":
        return False
    if "unittest" in sys.modules and not getattr(srv, "_allow_auto_vlm_in_tests", False):
        return False
    if isinstance(getattr(ctx, "run_controls", None), dict) and ctx.run_controls.get("auto_vlm") is False:
        return False
    if is_local_gpu_rendering(srv) or _has_local_queued_work(srv, proj_dir):
        return False
    _, vlm_mod = _import_critique()
    if not vlm_mod.find_wgp_python(vlm_mod.find_wgp_root(ctx)):
        return False
    return not _external_gpu_busy()


def _run_vlm_for_targets(srv: Any, ctx: Any, slug: str, sids: list[str] | None = None, run_anchors: bool = False, anchor_ids: list[str] | None = None, model: str | None = None, take_ids: dict[str, str] | None = None, force: bool = False) -> dict:
    global _vlm_busy
    critique, vlm_mod = _import_critique()
    _vlm_busy = True
    _vlm_running_sids.update(sids or [])
    try:
        srv.broadcast_log(f"[CRITIQUE_VLM_START] {json.dumps({'slug': slug, 'scene_ids': sids or [], 'anchors': run_anchors})}")
        res = vlm_mod.run_vlm_critique(ctx, scene_ids=sids or None, anchors=run_anchors, anchor_ids=anchor_ids, model=model, force=force, take_ids=take_ids)
        if not res.get("skipped"):
            srv.broadcast_log(f"[Studio UI Critique] VLM QA complete ({res.get('model')}, {res.get('elapsed')}s)")
        else:
            srv.broadcast_log(f"[Studio UI Critique] VLM check skipped ({res.get('skipped')})")
        for usid in res.get("updated_scenes") or (sids or []):
            ud = critique.load_scene_critique(ctx, usid)
            srv.broadcast_log(f"[CRITIQUE_UPDATED] {json.dumps({'slug': slug, 'kind': 'scene', 'scene_id': usid, 'summary': critique.summarize(ud)})}")
        if run_anchors:
            srv.broadcast_log(f"[CRITIQUE_UPDATED] {json.dumps({'slug': slug, 'kind': 'anchor'})}")
        return res
    finally:
        _vlm_running_sids.difference_update(sids or [])
        _vlm_busy = False


def _schedule_vlm_retry(srv: Any, config_path: Path, project_slug: str, delay_s: float = 15.0) -> None:
    prev = _auto_vlm_retry_timers.pop(project_slug, None)
    if prev is not None:
        try:
            prev.cancel()
        except Exception:
            pass
    t = threading.Timer(delay_s, lambda: schedule_idle_vlm_drain(srv, config_path, project_slug))
    t.daemon = True
    _auto_vlm_retry_timers[project_slug] = t
    t.start()


def maybe_kick_idle_vlm_drain(srv: Any, proj_dir_or_cfg: str | Path, project_slug: str, vlm_q: list[dict] | None = None, min_interval_s: float = 12.0) -> bool:
    """Auto-starts pending idle-GPU VLM checks observed via queue/critique polling (e.g. after restart)."""
    if "unittest" in sys.modules and not getattr(srv, "_allow_auto_vlm_in_tests", False) and not getattr(srv, "_allow_agent_wake_in_tests", False):
        return False
    if _vlm_busy or _vlm_lock.locked():
        return False
    if vlm_q is not None and not any(isinstance(x, dict) and x.get("status") == "queued" for x in vlm_q):
        return False
    if getattr(srv, "dummy_render_mode", False) or os.environ.get("MVG_AUTO_VLM", "1") == "0":
        return False
    p = Path(proj_dir_or_cfg)
    proj_dir = p.parent if p.is_file() else p
    if is_local_gpu_rendering(srv) or _has_local_queued_work(srv, proj_dir):
        return False
    now = time.time()
    if now < _auto_vlm_cooldown_until.get(project_slug, 0.0):
        return False
    if (now - _last_auto_vlm_kick.get(project_slug, 0.0)) < min_interval_s:
        return False
    cfg_f = p if p.is_file() else None
    if cfg_f is None:
        try:
            from .server_security import resolve_config_in_project_safe
        except ImportError:
            from server_security import resolve_config_in_project_safe
        cfg_f = resolve_config_in_project_safe(proj_dir)
    if cfg_f is None:
        return False
    _last_auto_vlm_kick[project_slug] = now
    schedule_idle_vlm_drain(srv, cfg_f, project_slug)
    return True


def schedule_idle_vlm_drain(srv: Any, config_path: str | Path, project_slug: str, anchor_ids: list[str] | None = None) -> None:
    """Drains pending Tier 1 VLM critiques while local GPU is idle, then notifies batch-end wake hook."""
    global _vlm_rerun_requested
    if is_local_gpu_rendering(srv):
        return
    if "unittest" in sys.modules and not getattr(srv, "_allow_auto_vlm_in_tests", False) and not getattr(srv, "_allow_agent_wake_in_tests", False):
        return

    def _drain():
        global _vlm_rerun_requested
        if not _vlm_lock.acquire(blocking=False):
            with _vlm_ctrl_lock:
                _vlm_rerun_requested = True
            return
        critique, vlm_mod = _import_critique()
        wm = _wake_mod()
        ctx = None
        vlm_ran_ok = True
        try:
            while True:
                with _vlm_ctrl_lock:
                    _vlm_rerun_requested = False
                # Wait briefly for any in-flight Tier 0 worker to persist JSON + unreviewed_takes
                with _critique_exec_lock:
                    ctx = _load_ctx(srv, Path(config_path))
                if not _should_auto_run_vlm(srv, ctx, ctx.project_dir):
                    vlm_ran_ok = False
                    if (
                        not getattr(srv, "dummy_render_mode", False)
                        and os.environ.get("MVG_AUTO_VLM", "1") != "0"
                        and not ("unittest" in sys.modules)
                        and not is_local_gpu_rendering(srv)
                        and not _has_local_queued_work(srv, ctx.project_dir)
                        and vlm_mod.find_wgp_python(vlm_mod.find_wgp_root(ctx))
                        and get_vlm_queue_items(srv, project_slug, ctx=ctx)
                    ):
                        _schedule_vlm_retry(srv, Path(config_path), project_slug, delay_s=15.0)
                    return
                chars = getattr(ctx, "characters", None) or {}
                smap = {str(s["id"]).upper(): s for s in (ctx.scenes or []) if isinstance(s, dict) and s.get("id")}
                cdir = critique.critique_dir(ctx)
                pending: list[tuple[float, str, str]] = []
                for p in cdir.glob("*.json"):
                    if p.name in ("anchors.json", "review_state.json"):
                        continue
                    try:
                        d = json.loads(p.read_text(encoding="utf-8"))
                    except Exception:
                        continue
                    sid = str(d.get("scene_id") or p.stem).upper()
                    sc = smap.get(sid)
                    if not sc or d.get("error"):
                        continue
                    pref_tid = _pending_take_ids.get((project_slug, sid)) or str(d.get("latest_take_id") or "").strip() or None
                    try:
                        from pipeline.critique_takes import get_take_entry, take_id_from_key
                    except ImportError:
                        from work.pipeline.critique_takes import get_take_entry, take_id_from_key
                    target_rec = get_take_entry(d, pref_tid, same_key_fn=critique.same_take_key) or d
                    if not target_rec.get("tier1_pending") or target_rec.get("tier1"):
                        continue
                    eff_tid = pref_tid or take_id_from_key(target_rec.get("take_key")) or None
                    _, tgt_key, _ = critique.resolve_scene_clip(ctx, sc, take_id=eff_tid)
                    if not tgt_key or not critique.same_take_key(target_rec.get("take_key"), tgt_key):
                        continue
                    if not vlm_mod.build_scene_checklist(sc, chars):
                        res_empty = vlm_mod.apply_vlm_results(ctx, {"model": None, "results": []}, {"_empty_scenes": [{"sid": sid, "take_id": eff_tid or "", "take_key": tgt_key}]})
                        if res_empty.get("updated_scenes"):
                            ud = critique.load_scene_critique(ctx, sid)
                            srv.broadcast_log(f"[CRITIQUE_UPDATED] {json.dumps({'slug': project_slug, 'kind': 'scene', 'scene_id': sid, 'summary': critique.summarize(ud)})}")
                        continue
                    pending.append((float(target_rec.get("created_at") or d.get("created_at") or 0.0), sid, eff_tid or ""))
                pending.sort(reverse=True)
                pending_sids = [sid for _, sid, _ in pending]
                take_id_map = {sid: tid for _, sid, tid in pending if tid}

                for i in range(0, len(pending_sids), 3):
                    if not _should_auto_run_vlm(srv, ctx, ctx.project_dir):
                        srv.broadcast_log("[Studio UI Critique] Pausing auto VLM queue: local GPU busy.")
                        vlm_ran_ok = False
                        return
                    batch = pending_sids[i:i + 3]
                    batch_tids = {sid: take_id_map[sid] for sid in batch if sid in take_id_map}
                    srv.broadcast_log(f"[Studio UI Critique] GPU idle — auto-running Tier 1 VLM QA on {', '.join(batch)}...")
                    _run_vlm_for_targets(
                        srv, ctx, project_slug, sids=batch, run_anchors=(i == 0 and bool(anchor_ids)),
                        anchor_ids=anchor_ids if i == 0 else None, take_ids=batch_tids or None,
                    )
                if not pending_sids and anchor_ids and _should_auto_run_vlm(srv, ctx, ctx.project_dir):
                    _run_vlm_for_targets(srv, ctx, project_slug, sids=None, run_anchors=True, anchor_ids=anchor_ids)
                with _vlm_ctrl_lock:
                    if not _vlm_rerun_requested:
                        break
        except Exception as exc:
            vlm_ran_ok = False
            _auto_vlm_cooldown_until[project_slug] = time.time() + 120.0
            srv.broadcast_log(f"[Studio UI Critique Warning] Auto VLM error: {exc}")
        finally:
            _vlm_lock.release()
            with _vlm_ctrl_lock:
                rerun_after_release = _vlm_rerun_requested
                _vlm_rerun_requested = False
            if vlm_ran_ok and rerun_after_release and not is_local_gpu_rendering(srv) and (ctx is None or not _has_local_queued_work(srv, ctx.project_dir)):
                schedule_idle_vlm_drain(srv, config_path, project_slug, anchor_ids=anchor_ids)
            elif vlm_ran_ok and wm is not None and ctx is not None and not is_local_gpu_rendering(srv) and not _has_local_queued_work(srv, ctx.project_dir):
                try:
                    wm.maybe_wake_after_batch(srv, ctx.project_dir, project_slug)
                except Exception as wexc:
                    srv.broadcast_log(f"[Studio UI Agent Wake Warning] {wexc}")

    threading.Thread(target=_drain, name=f"critique_vlm_idle_{project_slug}", daemon=True).start()


def schedule_post_render_critique(srv: Any, config_path: str | Path, project_slug: str, out_name: str, scene_id: str | None = None, is_anchor: bool = False, take_id: str | None = None, backend: str = "local") -> None:
    """Runs Tier 0 CPU critique asynchronously on the newly completed take, records batch state, then triggers idle-GPU VLM."""
    _auto_vlm_cooldown_until.pop(project_slug, None)
    def _worker():
        critique, _ = _import_critique()
        wm = _wake_mod()
        try:
            aid_done = None
            with _critique_exec_lock:
                ctx = _load_ctx(srv, Path(config_path))
                if is_anchor:
                    aid_done = critique.anchor_id_from_cfg(out_name)
                    doc = critique.critique_anchors(ctx, anchor_ids=[aid_done] if aid_done else None, force=True)
                    badge = _anchor_badge((doc.get("anchors") or {}).get(aid_done))
                    srv.broadcast_log(f"[CRITIQUE_UPDATED] {json.dumps({'slug': project_slug, 'kind': 'anchor', 'anchor_id': aid_done, 'summary': badge})}")
                    if wm is not None and aid_done:
                        wm.record_completed_local_take(srv, ctx.project_dir, project_slug, kind="anchor", target_id=aid_done, take_id=str(take_id or ""), out_name=out_name, backend=backend)
                else:
                    sid = str(scene_id or srv.derive_scene_id(out_name or "")).upper()
                    if not sid:
                        return
                    data = critique.critique_scene(ctx, sid, force=True, sheet=True, take_id=take_id, dense_strip=True)
                    eff_tid = str(take_id or data.get("take_id") or "").strip()
                    if eff_tid:
                        _pending_take_ids[(project_slug, sid)] = eff_tid
                    summ = critique.summarize(data)
                    first_line = critique.format_report(data).splitlines()[0]
                    srv.broadcast_log(f"[Studio UI Critique] {first_line}")
                    srv.broadcast_log(f"[CRITIQUE_UPDATED] {json.dumps({'slug': project_slug, 'kind': 'scene', 'scene_id': sid, 'summary': summ})}")
                    if wm is not None:
                        wm.record_completed_local_take(srv, ctx.project_dir, project_slug, kind="scene", target_id=sid, take_id=eff_tid, out_name=out_name, backend=backend)
            schedule_idle_vlm_drain(srv, config_path, project_slug, anchor_ids=[aid_done] if aid_done else None)
        except Exception as exc:
            srv.broadcast_log(f"[Studio UI Critique Warning] {out_name}: {exc}")

    threading.Thread(target=_worker, name=f"critique_{out_name}", daemon=True).start()


def _scene_response(ctx: Any, slug: str, sid: str, critique_mod, vlm_mod, data: dict | None, srv: Any, take_id: str | None = None) -> dict:
    sc = next((s for s in (ctx.scenes or []) if str(s.get("id") or "").upper() == sid), None)
    active_clip_p, active_key, _ = critique_mod.resolve_scene_clip(ctx, sc) if sc else (None, "", "")
    req_tid = str(take_id or "").strip()
    if req_tid and sc:
        try:
            from pipeline.critique_takes import get_take_entry
        except ImportError:
            from work.pipeline.critique_takes import get_take_entry
        cmp_clip_p, cmp_key, _ = critique_mod.resolve_scene_clip(ctx, sc, take_id=req_tid)
        raw_entry = get_take_entry(data, req_tid, same_key_fn=critique_mod.same_take_key) if (isinstance(data, dict) and not data.get("error")) else None
        valid_data = raw_entry if (isinstance(raw_entry, dict) and not raw_entry.get("error")) else None
    else:
        cmp_clip_p, cmp_key = active_clip_p, active_key
        valid_data = data if (isinstance(data, dict) and not data.get("error")) else None
    summ = critique_mod.summarize(valid_data, active_key=cmp_key) if valid_data else {"state": "none"}
    is_current = bool(valid_data and cmp_key and critique_mod.same_take_key(valid_data.get("take_key"), cmp_key))
    vlm_avail = bool(vlm_mod.find_wgp_python(vlm_mod.find_wgp_root(ctx)))
    chars = getattr(ctx, "characters", None) or {}
    has_checks = bool(sc and vlm_mod.build_scene_checklist(sc, chars))
    t1 = (valid_data or {}).get("tier1") or {}
    if sid in _vlm_running_sids:
        vlm_status = "running"
    elif t1 and is_current and (not t1.get("take_key") or critique_mod.same_take_key(t1.get("take_key"), cmp_key)):
        vlm_status = "done" if (t1.get("checks") or has_checks) else "no_checks"
    elif valid_data and not has_checks:
        vlm_status = "no_checks"
    elif t1 and not is_current:
        vlm_status = "stale"
    elif valid_data and summ.get("vlm_pending"):
        vlm_status = "queued" if vlm_avail else "unavailable"
    else:
        vlm_status = "none" if vlm_avail else "unavailable"

    sheet = valid_data.get("sheet") if valid_data else ""
    report = critique_mod.format_report(valid_data) if valid_data else (f"{sid}: {data['error']}" if (isinstance(data, dict) and data.get("error")) else f"{sid}: No critique cached yet.")
    return {
        "success": True, "slug": slug, "scene_id": sid, "take_id": req_tid or None, "summary": summ, "report": report,
        "critique": valid_data,
        "is_current": is_current,
        "active_clip": active_clip_p.name if active_clip_p else "",
        "target_clip": cmp_clip_p.name if cmp_clip_p else "",
        "checked_clip": valid_data.get("clip") if valid_data else "",
        "checked_at": valid_data.get("created_at") if valid_data else None,
        "vlm_status": vlm_status,
        "vlm_model": t1.get("model"),
        "vlm_checked_at": t1.get("checked_at"),
        "sheet_url": f"/media/{slug}/critique/{sheet}?t={int(valid_data.get('created_at') or time.time())}" if sheet else "",
        "gpu_busy": is_local_gpu_rendering(srv),
        "vlm_running": _vlm_busy,
        "vlm_available": vlm_avail,
    }


def handle_critique_get(handler, srv, path: str, parsed, require_project_fn) -> bool:
    """Dispatches GET /api/project/<slug>/critique[/<sid>]. Returns True if handled."""
    if not path.startswith("/api/project/"):
        return False
    tail = unquote(path[len("/api/project/"):].strip("/"))
    parts = [p for p in tail.split("/") if p]
    if len(parts) < 2 or parts[1] != "critique":
        return False
    slug = parts[0]
    qs = parse_qs(parsed.query)
    cfg_name = qs.get("config", [None])[0]
    proj_dir, cfg_file = require_project_fn(handler, srv, slug, config_name=cfg_name, need_cfg=True)
    if not proj_dir:
        return True
    critique, vlm_mod = _import_critique()
    ctx = _load_ctx(srv, cfg_file)
    compute = qs.get("compute", [""])[0] in ("1", "true", "yes")
    force = qs.get("force", [""])[0] in ("1", "true", "yes")
    take_id = (qs.get("take_id", [None])[0] or "").strip() or None

    if len(parts) == 2:
        if qs.get("anchors", [""])[0] in ("1", "true", "yes") and compute:
            anchors_doc = critique.critique_anchors(ctx, force=force)
        else:
            anchors_doc = critique.load_anchors_critique(ctx)
        if compute:
            for sc in ctx.scenes:
                if sc.get("id"):
                    critique.critique_scene(ctx, sc["id"], force=force, sheet=True)
        scenes = critique.summarize_all_scenes(proj_dir)
        for sc in (ctx.scenes or []):
            sid_u = str(sc.get("id") or "").upper()
            if sid_u in scenes:
                _, ak, _ = critique.resolve_scene_clip(ctx, sc)
                if ak and not critique.same_take_key(scenes[sid_u].get("take_key"), ak):
                    scenes[sid_u]["stale"] = True
        issues_brief = _collect_issue_briefs(ctx)
        vlm_q = get_vlm_queue_items(srv, slug, ctx=ctx)
        if vlm_q:
            maybe_kick_idle_vlm_drain(srv, cfg_file, slug, vlm_q=vlm_q)
        a_sum = {aid: _anchor_badge(entry) for aid, entry in (anchors_doc.get("anchors") or {}).items()}
        handler.send_json({
            "success": True, "slug": slug, "scenes": scenes, "issues": issues_brief, "vlm_queue": vlm_q,
            "anchors": a_sum, "pairs": anchors_doc.get("pairs") or {},
            "gpu_busy": is_local_gpu_rendering(srv), "vlm_running": _vlm_busy,
            "vlm_available": bool(vlm_mod.find_wgp_python(vlm_mod.find_wgp_root(ctx))),
        })
        return True

    sid = parts[2].upper()
    if sid == "ANCHORS":
        doc = critique.critique_anchors(ctx, force=force) if (compute or force) else critique.load_anchors_critique(ctx)
        handler.send_json({"success": True, "slug": slug, "report": critique.format_anchors_report(doc), "anchors_doc": doc, "gpu_busy": is_local_gpu_rendering(srv), "vlm_running": _vlm_busy})
        return True

    if qs.get("compute", [""])[0] in ("0", "false", "no"):
        data = critique.load_scene_critique(ctx, sid)
    else:
        data = critique.critique_scene(ctx, sid, force=force, sheet=True, take_id=take_id)
    handler.send_json(_scene_response(ctx, slug, sid, critique, vlm_mod, data, srv, take_id=take_id))
    return True


def handle_critique_post(handler, srv, path: str, body: dict | None, require_project_fn) -> bool:
    """Dispatches POST /api/project/<slug>/critique/(run|queue|dismiss). Returns True if handled."""
    global _vlm_busy
    if not path.startswith("/api/project/"):
        return False
    tail = unquote(path[len("/api/project/"):].strip("/"))
    parts = [p for p in tail.split("/") if p]
    if len(parts) != 3 or parts[1] != "critique" or parts[2] not in ("run", "queue", "dismiss"):
        return False
    slug = parts[0]
    b = body or {}
    proj_dir, cfg_file = require_project_fn(handler, srv, slug, config_name=b.get("config"), need_cfg=True)
    if not proj_dir:
        return True

    critique, vlm_mod = _import_critique()
    ctx = _load_ctx(srv, cfg_file)
    if parts[2] == "dismiss":
        sid_d = str(b.get("scene_id") or "").strip().upper()
        targets = [sid_d] if sid_d else ([str(s.get("id") or "").upper() for s in ctx.scenes if s.get("id")] if b.get("all") else [])
        for ts in targets:
            cur = critique.load_scene_critique(ctx, ts)
            if not cur:
                continue
            changed = False
            if cur.get("tier1_pending"):
                cur["tier1_pending"] = False
                changed = True
            for trec in (cur.get("by_take") or {}).values():
                if isinstance(trec, dict) and trec.get("tier1_pending"):
                    trec["tier1_pending"] = False
                    changed = True
            if changed:
                critique.save_scene_critique(ctx, ts, cur)
                srv.broadcast_log(f"[CRITIQUE_UPDATED] {json.dumps({'slug': slug, 'kind': 'scene', 'scene_id': ts, 'summary': critique.summarize(cur)})}")
        handler.send_json({"success": True, "slug": slug, "vlm_queue": get_vlm_queue_items(srv, slug, ctx=ctx)})
        return True
    if parts[2] == "queue":
        if not vlm_mod.find_wgp_python(vlm_mod.find_wgp_root(ctx)):
            handler.send_error_json("Wan2GP venv / Qwen3-VL checkpoints not found; Tier 1 VLM unavailable.", status=HTTPStatus.BAD_REQUEST)
            return True
        sid_q = str(b.get("scene_id") or "").strip().upper() or None
        targets = [str(x).strip().upper() for x in (b.get("scene_ids") or []) if str(x).strip()]
        if sid_q and sid_q not in targets:
            targets.insert(0, sid_q)
        if b.get("all") and not targets:
            targets = [str(s.get("id") or "").upper() for s in (ctx.scenes or []) if s.get("id")]
        take_id = str(b.get("take_id") or "").strip() or None
        chars = getattr(ctx, "characters", None) or {}
        smap = {str(s.get("id") or "").upper(): s for s in (ctx.scenes or []) if isinstance(s, dict) and s.get("id")}
        try:
            from pipeline.critique_takes import take_id_from_key
        except ImportError:
            from work.pipeline.critique_takes import take_id_from_key
        last_doc = None
        for ts in targets:
            sc_t = smap.get(ts)
            if not sc_t or not vlm_mod.build_scene_checklist(sc_t, chars):
                continue
            cur = critique.critique_scene(ctx, ts, force=False, sheet=True, take_id=take_id)
            if not isinstance(cur, dict) or cur.get("error"):
                continue
            eff_tid = take_id or str(cur.get("take_id") or take_id_from_key(cur.get("take_key")) or cur.get("latest_take_id") or "").strip() or None
            if eff_tid:
                _pending_take_ids[(slug, ts)] = eff_tid
                cur["latest_take_id"] = eff_tid
            by_take = cur.get("by_take") if isinstance(cur.get("by_take"), dict) else {}
            if eff_tid and eff_tid in by_take and isinstance(by_take[eff_tid], dict):
                by_take[eff_tid]["tier1"] = None
                by_take[eff_tid]["tier1_pending"] = True
            top_tk = cur.get("take_key") or ""
            if (not eff_tid) or (not top_tk) or take_id_from_key(top_tk) == eff_tid:
                cur["tier1"] = None
                cur["tier1_pending"] = True
            critique.save_scene_critique(ctx, ts, cur)
            last_doc = cur
            srv.broadcast_log(f"[CRITIQUE_UPDATED] {json.dumps({'slug': slug, 'kind': 'scene', 'scene_id': ts, 'summary': critique.summarize(cur)})}")
        _last_auto_vlm_kick[slug] = time.time()
        vlm_q = get_vlm_queue_items(srv, slug, ctx=ctx)
        if len(targets) == 1 and last_doc:
            resp = _scene_response(ctx, slug, targets[0], critique, vlm_mod, last_doc, srv, take_id=take_id)
            resp["queued"] = True
        elif len(targets) == 1 and targets[0] in smap and not vlm_mod.build_scene_checklist(smap[targets[0]], chars):
            resp = {"success": True, "slug": slug, "queued": False, "vlm_status": "no_checks"}
        else:
            resp = {"success": True, "slug": slug, "queued": bool(last_doc)}
        resp["vlm_queue"] = vlm_q
        handler.send_json(resp)
        return True
    sid = str(b.get("scene_id") or "").strip().upper() or None
    sids = [str(x).strip().upper() for x in (b.get("scene_ids") or []) if str(x).strip()]
    if sid and sid not in sids:
        sids.insert(0, sid)
    run_anchors = bool(b.get("anchors"))
    anchor_ids = [str(x).strip() for x in (b.get("anchor_ids") or []) if str(x).strip()] or None
    force = bool(b.get("force", False))
    run_vlm = bool(b.get("run_vlm", False))
    take_id = str(b.get("take_id") or "").strip() or None
    take_ids = {ts: take_id for ts in sids} if (take_id and sids) else None

    if run_vlm:
        _auto_vlm_cooldown_until.pop(slug, None)
        if is_local_gpu_rendering(srv):
            handler.send_json({"error": "GPU is busy rendering. Wait until local GPU workers finish before running local VLM QA.", "gpu_busy": True}, status=HTTPStatus.CONFLICT)
            return True
        if not vlm_mod.find_wgp_python(vlm_mod.find_wgp_root(ctx)):
            handler.send_error_json("Wan2GP venv / Qwen3-VL checkpoints not found; Tier 1 VLM unavailable.", status=HTTPStatus.BAD_REQUEST)
            return True
        if not _vlm_lock.acquire(blocking=False):
            handler.send_json({"error": "Local VLM check is already running.", "vlm_running": True}, status=HTTPStatus.CONFLICT)
            return True

    # Run Tier 0 immediately first
    t0_results: list[dict] = []
    if b.get("all") and not sids:
        sids = [str(s.get("id") or "").upper() for s in ctx.scenes if s.get("id")]
    for target_sid in sids:
        t0_results.append(critique.critique_scene(ctx, target_sid, force=force, sheet=True, take_id=take_id))
    if run_anchors or anchor_ids:
        critique.critique_anchors(ctx, anchor_ids=anchor_ids, force=force)

    first_data = t0_results[0] if len(t0_results) == 1 else None
    if not run_vlm:
        resp = _scene_response(ctx, slug, sids[0], critique, vlm_mod, first_data, srv, take_id=take_id) if first_data else {
            "success": True, "slug": slug, "count": len(t0_results), "scenes": critique.summarize_all_scenes(proj_dir),
        }
        handler.send_json(resp)
        return True

    def _run_vlm_bg():
        run_ok = True
        try:
            _run_vlm_for_targets(srv, ctx, slug, sids=sids or None, run_anchors=run_anchors, anchor_ids=anchor_ids, model=b.get("model"), take_ids=take_ids, force=force)
        except Exception as exc:
            run_ok = False
            srv.broadcast_log(f"[Studio UI Critique Error] VLM check failed: {exc}")
        finally:
            _vlm_lock.release()
            wm = _wake_mod()
            if run_ok and wm is not None and not is_local_gpu_rendering(srv) and not _has_local_queued_work(srv, ctx.project_dir):
                try:
                    wm.maybe_wake_after_batch(srv, ctx.project_dir, slug)
                except Exception as wexc:
                    srv.broadcast_log(f"[Studio UI Agent Wake Warning] {wexc}")

    if b.get("sync"):
        _run_vlm_bg()
        updated = critique.load_scene_critique(ctx, sids[0]) if len(sids) == 1 else None
        resp = _scene_response(ctx, slug, sids[0], critique, vlm_mod, updated, srv, take_id=take_id) if updated else {
            "success": True, "slug": slug, "scenes": critique.summarize_all_scenes(proj_dir),
        }
        handler.send_json(resp)
        return True

    threading.Thread(target=_run_vlm_bg, name=f"critique_vlm_{slug}", daemon=True).start()
    base = _scene_response(ctx, slug, sids[0], critique, vlm_mod, first_data, srv, take_id=take_id) if first_data else {"success": True, "slug": slug}
    base["vlm_started"] = True
    handler.send_json(base)
    return True
