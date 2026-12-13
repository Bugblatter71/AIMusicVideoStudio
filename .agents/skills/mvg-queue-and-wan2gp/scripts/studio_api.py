#!/usr/bin/env python3
"""Prefix-matchable CLI client for the live Studio UI HTTP server (http://127.0.0.1:7860).

Using this script instead of inline `python -c` or `Invoke-RestMethod` one-liners keeps every
unsandboxed Studio API call under a single static prefix (`python .agents/skills/mvg-queue-and-wan2gp/scripts/studio_api.py ...`)
so Antigravity permission grants match without re-prompting.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE_URL = "http://127.0.0.1:7860"


def _req(method: str, path: str, body: dict | bytes | None = None, timeout: int = 20) -> dict:
    data = None
    headers: dict[str, str] = {}
    if isinstance(body, bytes):
        data = body
        headers["Content-Type"] = "application/json"
    elif body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{BASE_URL}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        print(f"HTTP {exc.code}: {raw}", file=sys.stderr)
        sys.exit(1)


def _default_cfg_path(slug: str) -> Path:
    pdir = Path("projects") / slug
    jsons = [p for p in sorted(pdir.glob("*.json")) if not p.name.startswith("state_hashes")]
    if not jsons:
        raise FileNotFoundError(f"No project JSON found in {pdir}")
    return jsons[-1]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Studio UI HTTP API helper")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status")
    p_q = sub.add_parser("queue"); p_q.add_argument("slug"); p_q.add_argument("--queued-only", action="store_true")
    p_gp = sub.add_parser("get-project"); p_gp.add_argument("slug"); p_gp.add_argument("--out")
    p_pp = sub.add_parser("put-project"); p_pp.add_argument("slug"); p_pp.add_argument("file", nargs="?"); p_pp.add_argument("--expected-mtime")
    p_st = sub.add_parser("start"); p_st.add_argument("slug"); p_st.add_argument("args", nargs="*")
    sub.add_parser("stop")
    p_ro = sub.add_parser("reorder"); p_ro.add_argument("slug"); p_ro.add_argument("id"); p_ro.add_argument("target_id"); p_ro.add_argument("position", nargs="?", default="before")
    p_cl = sub.add_parser("clear-queue"); p_cl.add_argument("slug")
    p_rm = sub.add_parser("remove-queue"); p_rm.add_argument("slug"); p_rm.add_argument("id")
    p_en = sub.add_parser("enqueue"); p_en.add_argument("slug"); p_en.add_argument("ids", nargs="+")
    p_ea = sub.add_parser("enqueue-all"); p_ea.add_argument("slug")
    p_at = sub.add_parser("activate-take"); p_at.add_argument("slug"); p_at.add_argument("scene_id"); p_at.add_argument("take_id")
    p_cr = sub.add_parser("critique"); p_cr.add_argument("slug"); p_cr.add_argument("scene_id", nargs="?"); p_cr.add_argument("--run", action="store_true"); p_cr.add_argument("--vlm", action="store_true"); p_cr.add_argument("--force", action="store_true"); p_cr.add_argument("--take-id")
    p_sc = sub.add_parser("stitch"); p_sc.add_argument("slug")
    p_aw = sub.add_parser("arm-wake"); p_aw.add_argument("slug", nargs="?")
    p_dw = sub.add_parser("disarm-wake"); p_dw.add_argument("slug", nargs="?")
    p_ws = sub.add_parser("wake-status"); p_ws.add_argument("slug", nargs="?")
    p_wt = sub.add_parser("wake-toggle"); p_wt.add_argument("slug"); p_wt.add_argument("state", choices=("on", "off"))
    p_mr = sub.add_parser("mark-reviewed"); p_mr.add_argument("slug"); p_mr.add_argument("json_file", nargs="?")
    p_lg = sub.add_parser("logs"); p_lg.add_argument("--tail", type=int, default=80); p_lg.add_argument("--grep", default="")

    a = ap.parse_args(argv)
    q_slug = urllib.parse.quote(getattr(a, "slug", ""), safe="")

    if a.cmd == "status":
        out = _req("GET", "/api/render/status")
    elif a.cmd == "queue":
        res = _req("GET", f"/api/project/{q_slug}/queue")
        items = res.get("queue") or []
        if a.queued_only:
            items = [x for x in items if x.get("status") in ("rendering", "queued", "failed")]
        out = {"slug": a.slug, "items": [(x.get("scene_id"), x.get("status"), x.get("output_filename"), x.get("reason")) for x in items], "vlm_queue": res.get("vlm_queue") or []}
    elif a.cmd == "get-project":
        out = _req("GET", f"/api/project/{q_slug}")
        if a.out:
            Path(a.out).write_text(json.dumps(out.get("data", out), indent=2), encoding="utf-8")
            out = {"saved_to": a.out}
    elif a.cmd == "put-project":
        src = Path(a.file) if a.file else _default_cfg_path(a.slug)
        em_q = f"?expected_mtime={urllib.parse.quote(str(a.expected_mtime), safe='')}" if getattr(a, "expected_mtime", None) else ""
        res = _req("PUT", f"/api/project/{q_slug}{em_q}", src.read_bytes(), timeout=30)
        q_act = [(x.get("scene_id"), x.get("status")) for x in (res.get("queue") or []) if x.get("status") in ("rendering", "queued", "failed")]
        out = {"success": res.get("success"), "saved": res.get("saved"), "config_mtime": res.get("config_mtime"), "active_or_queued": q_act}
    elif a.cmd == "start":
        out = _req("POST", "/api/render/start", {"slug": a.slug, "args": a.args, "enabled_engines": {"local": True, "fal": False, "minimax": False}})
    elif a.cmd == "stop":
        out = _req("POST", "/api/render/stop", {})
    elif a.cmd == "reorder":
        res = _req("POST", "/api/queue/reorder", {"slug": a.slug, "id": a.id, "target_id": a.target_id, "position": a.position})
        out = {"active_or_queued": [(x.get("scene_id"), x.get("status")) for x in (res.get("queue") or []) if x.get("status") in ("rendering", "queued")]}
    elif a.cmd == "clear-queue":
        res = _req("POST", "/api/queue/clear", {"slug": a.slug})
        out = {"success": res.get("success"), "active_or_queued": [(x.get("scene_id"), x.get("status"), x.get("output_filename")) for x in (res.get("queue") or []) if x.get("status") in ("rendering", "queued")]}
    elif a.cmd == "remove-queue":
        res = _req("POST", "/api/queue/remove", {"slug": a.slug, "id": a.id})
        out = {"success": res.get("success"), "active_or_queued": [(x.get("scene_id"), x.get("status"), x.get("output_filename")) for x in (res.get("queue") or []) if x.get("status") in ("rendering", "queued")]}
    elif a.cmd == "enqueue":
        res = {}
        for iid in a.ids:
            res = _req("POST", "/api/queue/enqueue", {"slug": a.slug, "id": iid})
        out = {"success": res.get("success"), "active_or_queued": [(x.get("scene_id"), x.get("status"), x.get("output_filename")) for x in (res.get("queue") or []) if x.get("status") in ("rendering", "queued")]}
    elif a.cmd == "enqueue-all":
        res = _req("POST", "/api/queue/enqueue_all", {"slug": a.slug})
        out = {"success": res.get("success"), "active_or_queued": [(x.get("scene_id"), x.get("status"), x.get("output_filename")) for x in (res.get("queue") or []) if x.get("status") in ("rendering", "queued")]}
    elif a.cmd == "activate-take":
        out = _req("POST", "/api/takes/activate", {"project": a.slug, "scene_id": a.scene_id, "take_id": a.take_id})
    elif a.cmd == "critique":
        if a.run:
            pay = {"force": a.force, "run_vlm": a.vlm}
            if a.scene_id and "," in a.scene_id:
                pay["scene_ids"] = [s.strip() for s in a.scene_id.split(",") if s.strip()]
            elif a.scene_id:
                pay["scene_id"] = a.scene_id
            else:
                pay["all"] = True
            if getattr(a, "take_id", None):
                pay["take_id"] = a.take_id
            out = _req("POST", f"/api/project/{q_slug}/critique/run", pay, timeout=60)
        else:
            sfx = f"/{urllib.parse.quote(a.scene_id, safe='')}" if a.scene_id else ""
            tid_q = f"?take_id={urllib.parse.quote(str(a.take_id), safe='')}" if getattr(a, "take_id", None) else ""
            out = _req("GET", f"/api/project/{q_slug}/critique{sfx}{tid_q}")
    elif a.cmd == "stitch":
        out = _req("POST", "/api/stitch", {"slug": a.slug})
    elif a.cmd == "arm-wake":
        cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
        lsa = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
        csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
        if not (cid and lsa and csrf):
            print("Missing ANTIGRAVITY_CONVERSATION_ID / ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN in agent environment.", file=sys.stderr)
            return 1
        out = _req("POST", "/api/agent/wake/arm", {"conversation_id": cid, "ls_address": lsa, "csrf_token": csrf, "slug": a.slug})
    elif a.cmd == "disarm-wake":
        out = _req("POST", "/api/agent/wake/disarm", {"slug": a.slug})
    elif a.cmd == "wake-status":
        ws_q = f"?slug={urllib.parse.quote(a.slug, safe='')}" if a.slug else ""
        out = _req("GET", f"/api/agent/wake{ws_q}")
    elif a.cmd == "wake-toggle":
        out = _req("POST", "/api/agent/wake/toggle", {"slug": a.slug, "enabled": a.state == "on"})
    elif a.cmd == "mark-reviewed":
        raw_items = json.loads(Path(a.json_file).read_text(encoding="utf-8")) if a.json_file else []
        items = raw_items.get("items", []) if isinstance(raw_items, dict) else list(raw_items or [])
        out = _req("POST", "/api/agent/wake/mark-reviewed", {"slug": a.slug, "items": items})
    elif a.cmd == "logs":
        req = urllib.request.Request(f"{BASE_URL}/api/render/events", method="GET")
        lines: list[str] = []
        try:
            with urllib.request.urlopen(req, timeout=1.0) as resp:
                while True:
                    raw = resp.readline()
                    if not raw:
                        break
                    s = raw.decode("utf-8", errors="replace").strip()
                    if s.startswith("data:"):
                        try:
                            lines.append(str(json.loads(s[5:].strip()).get("text") or ""))
                        except Exception:
                            pass
        except Exception:
            pass
        if a.grep:
            pat = a.grep.lower()
            idx_hits = [i for i, l in enumerate(lines) if pat in l.lower()]
            lines = [f"[{j}] {lines[j]}" for i in idx_hits for j in range(max(0, i - 3), min(len(lines), i + 4))]
        out = {"total_replayed": len(lines), "lines": lines[-a.tail:]}
    else:
        return 1

    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
