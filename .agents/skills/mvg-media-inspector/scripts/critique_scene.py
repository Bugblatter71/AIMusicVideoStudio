#!/usr/bin/env python3
"""Token-lean automated render critique CLI (Tier 0 CPU metrics + Tier 1 idle-GPU VLM QA)."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import urllib.request
from pathlib import Path

WORKSPACE_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(WORKSPACE_ROOT / "work"))

from pipeline.context import ProjectContext  # noqa: E402
from pipeline import critique, critique_vlm  # noqa: E402


def _resolve_project_json(proj_arg: str) -> Path:
    p = Path(proj_arg)
    if p.is_file():
        return p.resolve()
    if p.is_dir():
        jsons = [j for j in sorted(p.glob("*.json")) if not j.name.startswith("state_hashes")]
        if jsons:
            return jsons[-1].resolve()
    pdir = WORKSPACE_ROOT / "projects" / proj_arg
    if pdir.is_dir():
        jsons = [j for j in sorted(pdir.glob("*.json")) if not j.name.startswith("state_hashes")]
        if jsons:
            return jsons[-1].resolve()
    raise FileNotFoundError(f"Project config not found for '{proj_arg}'")


def _check_gpu_idle() -> str | None:
    """Returns reason string if GPU is busy rendering, else None."""
    try:
        with urllib.request.urlopen("http://127.0.0.1:7860/api/render/status", timeout=0.6) as resp:
            st = json.loads(resp.read().decode("utf-8"))
            if (st.get("engines") or {}).get("local", {}).get("running"):
                return "Studio local engine is actively rendering"
    except Exception:
        pass
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits"],
            text=True, timeout=3,
        ).strip().splitlines()[0]
        if int(out) >= 40:
            return f"GPU utilization is {out}% (>=40%)"
    except Exception:
        pass
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Low-token MVG render critique (Tier 0 CPU + optional Tier 1 local VLM)")
    ap.add_argument("project", help="Project slug (e.g. not_there_yet_v3) or path to project JSON")
    ap.add_argument("targets", nargs="*", help="Scene/anchor IDs (e.g. S09 S19 A09)")
    ap.add_argument("--all", action="store_true", help="Critique all scenes in the project")
    ap.add_argument("--anchors", action="store_true", help="Critique Stage 1 anchor images & start/anchor_end pairs")
    ap.add_argument("--vlm", action="store_true", help="Also run Tier 1 local Qwen3-VL visual QA (idle GPU only)")
    ap.add_argument("--model", default=None, help="Override local VLM model (4b | 8b)")
    ap.add_argument("--force", action="store_true", help="Re-run metrics even if cached for current active take")
    ap.add_argument("--force-vlm", action="store_true", help="Allow --vlm even if GPU busy check warns")
    ap.add_argument("--issues-only", action="store_true", help="Print only items with warnings/errors")
    ap.add_argument("--no-sheet", action="store_true", help="Do not write flag-only contact sheets")
    ap.add_argument("--json", action="store_true", help="Print machine-readable JSON output")
    args = ap.parse_args(argv)

    cfg_path = _resolve_project_json(args.project)
    ctx = ProjectContext(cfg_path)

    scene_ids = [t.upper() for t in args.targets if not t.upper().startswith("A")]
    anchor_ids = [t for t in args.targets if t.upper().startswith("A")]
    if args.all and not scene_ids:
        scene_ids = [str(s.get("id") or "").upper() for s in ctx.scenes if s.get("id")]
    if not scene_ids and not anchor_ids and not args.anchors:
        scene_ids = [str(s.get("id") or "").upper() for s in ctx.scenes if s.get("id")]

    if args.vlm and not args.force_vlm:
        busy = _check_gpu_idle()
        if busy:
            print(f"[Critique] Skipping --vlm: {busy}. Run CPU Tier 0 only or wait until GPU is idle.", file=sys.stderr)
            return 2

    scene_results: list[dict] = [critique.critique_scene(ctx, sid, force=args.force, sheet=not args.no_sheet) for sid in scene_ids]
    anchor_doc = critique.critique_anchors(ctx, anchor_ids=anchor_ids or None, force=args.force) if (args.anchors or anchor_ids) else None

    vlm_res = None
    if args.vlm:
        vlm_res = critique_vlm.run_vlm_critique(
            ctx,
            scene_ids=scene_ids or None,
            anchors=bool(args.anchors or anchor_ids),
            anchor_ids=anchor_ids or None,
            model=args.model,
            force=args.force,
        )
        scene_results = [critique.critique_scene(ctx, sid, force=False, sheet=not args.no_sheet) for sid in scene_ids]
        if args.anchors or anchor_ids:
            anchor_doc = critique.load_anchors_critique(ctx)

    if args.json:
        print(json.dumps({"scenes": scene_results, "anchors": anchor_doc, "vlm": vlm_res}, indent=2))
        return 0

    for d in scene_results:
        s = critique.summarize(d)
        if args.issues_only and s.get("state") == "ok":
            continue
        print(critique.format_report(d))
    if anchor_doc:
        rep = critique.format_anchors_report(anchor_doc, only_issues=args.issues_only)
        if rep and rep != "No anchors checked.":
            print(rep)
    return 0


if __name__ == "__main__":
    sys.exit(main())
