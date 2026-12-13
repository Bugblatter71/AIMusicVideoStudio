import json
import re
import sys
import time
from pathlib import Path

from .context import ProjectContext
from .media_utils import WORKSPACE_ROOT
from .prompts import extract_anchor_id
from .stage1_anchors import collect_missing_scene_anchors, import_anchors_from_dir, match_anchor_id, run_stage1_anchors
from .stage2_scenes import _scene_id_matches, run_stage2_scenes
from .stage3_master import run_stage3_assemble_master
from .wgp_bridge import LazyWgpSession, SessionRouter, write_engine_status


def print_catalog(ctx: ProjectContext):
    print("\n" + "=" * 88)
    prof_info = f" | profiles: {ctx.profiles_path.name}" if ctx.profiles_path else ""
    print(f"PROJECT: {ctx.project_name} ({ctx.json_path.name}{prof_info})")
    print("=" * 88)
    print(f"AVAILABLE ANCHOR RENDERERS (default_anchor_renderer = {ctx.default_anchor_renderer}):")
    print("-" * 88)
    for rid in sorted(ctx.anchor_renderers.keys(), key=lambda x: int(x) if x.isdigit() else 999):
        spec = ctx.anchor_renderers[rid]
        marker = "*DEFAULT*" if rid == str(ctx.default_anchor_renderer) else "         "
        steps = spec.get("num_inference_steps", "-")
        cfg_val = spec.get("guidance_scale", spec.get("embedded_guidance_scale", "-"))
        print(f"  [{rid:>2s}] {marker} | {spec['model_type']:28s} | steps={str(steps):2s}, cfg={str(cfg_val):4s} | {spec.get('name', '')}")

    print("\n" + "-" * 88)
    print(f"AVAILABLE VIDEO RENDERERS (default_video_renderer = {ctx.default_video_renderer}):")
    print("-" * 88)
    for rid in sorted(ctx.video_renderers.keys(), key=lambda x: int(x) if x.isdigit() else 999):
        spec = ctx.video_renderers[rid]
        marker = "*DEFAULT*" if rid == str(ctx.default_video_renderer) else "         "
        steps = spec.get("num_inference_steps", "-")
        phases = spec.get("guidance_phases", 1)
        print(f"  [{rid:>2s}] {marker} | {spec['model_type']:40s} | steps={str(steps):2s}, ph={phases} | {spec.get('name', '')}")

    print("\n" + "-" * 88)
    cur_res_num = ctx.get_resolution_number(ctx.current_resolution)
    print(f"AVAILABLE VIDEO RESOLUTIONS (current = #{cur_res_num} [{ctx.current_resolution}]):")
    print("-" * 88)
    for r_num in sorted(ctx.video_resolutions.keys(), key=lambda x: int(x) if x.isdigit() else 999):
        entry = ctx.video_resolutions[r_num]
        r_str = entry["resolution"] if isinstance(entry, dict) else str(entry)
        r_name = entry.get("name", "") if isinstance(entry, dict) else ""
        r_desc = entry.get("description", "") if isinstance(entry, dict) else ""
        marker = "*ACTIVE* " if str(cur_res_num) == str(r_num) else "         "
        print(f"  [{r_num:>2s}] {marker} | {r_str:10s} | {r_name:32s} | {r_desc}")

    print("\n" + "-" * 88)
    print(f"ANCHOR IMAGES ({len(ctx.anchors)} total in {ctx.anchors_dir}):")
    print("-" * 88)
    for sp in ctx.anchors:
        aid, target_path = ctx.resolve_anchor_path(sp)
        fn = target_path.name
        rid, rspec = ctx.resolve_anchor_renderer(sp)
        ovr = f"#{rid}(ovr)" if sp.get("renderer") is not None else f"#{rid}(def)"
        used_by = [sc["id"] for sc in ctx.scenes if extract_anchor_id(sc["anchor"]) == aid]
        exists = "OK" if target_path.exists() else "MISSING"
        print(f"  {aid:4s} | {ovr:8s} {rspec['model_type']:24s} | seed={sp['seed']} | [{exists}] {fn:52s} -> {', '.join(used_by)}")

    print("\n" + "-" * 88)
    print(f"VIDEO SCENES ({len(ctx.scenes)} total in {ctx.renders_dir}):")
    print("-" * 88)
    for sc in ctx.scenes:
        sid = sc["id"]
        dur = sc["end"] - sc["start"]
        aid, apath = ctx.resolve_anchor_path(sc["anchor"])
        mode = sc["mode"]
        vrid, vrspec = ctx.resolve_video_renderer(sc)
        vovr = f"#{vrid}(ovr)" if sc.get("renderer") is not None else f"#{vrid}(def)"
        print(f"  {sid:4s} | {vovr:8s} {vrspec['model_type']:28s} | {sc['start']:6.2f}s - {sc['end']:6.2f}s ({dur:5.2f}s) | Anchor: {aid:4s} | {mode}")
    print("=" * 88 + "\n")


def is_project_config(path: Path) -> bool:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return isinstance(data, dict) and "project" in data
    except Exception:
        return False


def resolve_project_config(arg: str | None) -> Path | None:
    if arg:
        raw_p = Path(arg)
        if raw_p.is_file() and is_project_config(raw_p):
            return raw_p.resolve()
        if raw_p.with_suffix(".json").is_file() and is_project_config(raw_p.with_suffix(".json")):
            return raw_p.with_suffix(".json").resolve()

        ws_p = WORKSPACE_ROOT / arg
        if ws_p.is_file() and is_project_config(ws_p):
            return ws_p.resolve()
        if ws_p.with_suffix(".json").is_file() and is_project_config(ws_p.with_suffix(".json")):
            return ws_p.with_suffix(".json").resolve()

        proj_p = WORKSPACE_ROOT / "projects" / arg
        if proj_p.is_file() and is_project_config(proj_p):
            return proj_p.resolve()
        if proj_p.with_suffix(".json").is_file() and is_project_config(proj_p.with_suffix(".json")):
            return proj_p.with_suffix(".json").resolve()

        for cand_dir in [raw_p, ws_p, proj_p]:
            if cand_dir.is_dir():
                jsons = [j for j in sorted(cand_dir.glob("*.json")) if is_project_config(j)]
                if jsons:
                    return jsons[-1].resolve()

        return None

    # Fallback when no arg is given
    cwd_jsons = [j for j in sorted(Path.cwd().glob("*.json")) if is_project_config(j) and j.name not in ("model_profiles.json", "project_template.json")]
    if len(cwd_jsons) == 1:
        return cwd_jsons[0].resolve()

    proj_dir = WORKSPACE_ROOT / "projects"
    if proj_dir.is_dir():
        proj_folders = [d for d in proj_dir.iterdir() if d.is_dir()]
        if len(proj_folders) == 1:
            jsons = [j for j in sorted(proj_folders[0].glob("*.json")) if is_project_config(j)]
            if jsons:
                return jsons[-1].resolve()

    return None


def parse_cli_and_config(argv: list[str]):
    json_arg: str | None = None
    cli_renderer: str | None = None
    cli_video_renderer: str | None = None
    cli_resolution: str | None = None
    cli_profiles: str | None = None
    cli_import_dir: str | None = None
    cli_skip_anchors: bool = False
    cli_backend: str = ""
    cli_upscale_backend: str = ""
    cli_from_chunk: str = ""
    other_tokens: list[str] = []

    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in ("--config", "-c") and i + 1 < len(argv):
            json_arg = argv[i + 1]
            i += 2
            continue
        if tok in ("--profiles", "--profiles-file", "-p") and i + 1 < len(argv):
            cli_profiles = argv[i + 1]
            i += 2
            continue
        if tok.lower().startswith("--profiles=") or tok.lower().startswith("--profiles-file="):
            cli_profiles = tok.split("=", 1)[1]
            i += 1
            continue
        if tok in ("--renderer", "--anchor-renderer", "-r") and i + 1 < len(argv):
            cli_renderer = argv[i + 1]
            i += 2
            continue
        if tok.lower().startswith("--renderer=") or tok.lower().startswith("--anchor-renderer="):
            cli_renderer = tok.split("=", 1)[1]
            i += 1
            continue
        if tok in ("--video-renderer", "--vrenderer", "-vr") and i + 1 < len(argv):
            cli_video_renderer = argv[i + 1]
            i += 2
            continue
        if tok.lower().startswith("--video-renderer=") or tok.lower().startswith("--vrenderer="):
            cli_video_renderer = tok.split("=", 1)[1]
            i += 1
            continue
        if tok in ("--res", "--resolution") and i + 1 < len(argv):
            cli_resolution = argv[i + 1]
            i += 2
            continue
        if tok.lower().startswith("--res=") or tok.lower().startswith("--resolution="):
            cli_resolution = tok.split("=", 1)[1]
            i += 1
            continue
        if tok in ("--import-anchors", "--import", "-ia") and i + 1 < len(argv):
            cli_import_dir = argv[i + 1]
            i += 2
            continue
        if tok.lower().startswith("--import-anchors=") or tok.lower().startswith("--import="):
            cli_import_dir = tok.split("=", 1)[1]
            i += 1
            continue
        if tok.lower() in ("--skip-anchors", "--no-anchors", "--video-only", "-vo"):
            cli_skip_anchors = True
            i += 1
            continue
        if tok == "--backend" and i + 1 < len(argv):
            cli_backend = argv[i + 1]; i += 2; continue
        if tok.lower().startswith("--backend="):
            cli_backend = tok.split("=", 1)[1]; i += 1; continue
        if tok.lower() == "--fal":
            cli_backend = "fal"; i += 1; continue
        if tok.lower() == "--minimax":
            cli_backend = "minimax"; i += 1; continue
        if tok.lower() == "--local":
            cli_backend = "local"; i += 1; continue
        if tok.lower() in ("--remote-wgp", "--remote-gpu", "--remote"):
            cli_backend = "remote_wgp"; i += 1; continue
        if tok == "--upscale-backend" and i + 1 < len(argv):
            cli_upscale_backend = argv[i + 1]; i += 2; continue
        if tok.lower().startswith("--upscale-backend="):
            cli_upscale_backend = tok.split("=", 1)[1]; i += 1; continue
        if tok in ("--from-chunk", "--chunk") and i + 1 < len(argv):
            cli_from_chunk = argv[i + 1].strip(); i += 2; continue
        if tok.lower().startswith("--from-chunk=") or tok.lower().startswith("--chunk="):
            cli_from_chunk = tok.split("=", 1)[1].strip(); i += 1; continue
        if tok.lower().endswith(".json") and json_arg is None:
            json_arg = tok
            i += 1
            continue
        other_tokens.append(tok)
        i += 1

    if json_arg is None:
        cand = None
        if other_tokens:
            cand = resolve_project_config(other_tokens[0])
            if cand:
                json_path = cand
                other_tokens.pop(0)
        if cand is None:
            cand = resolve_project_config(None)
            if cand:
                json_path = cand
            else:
                raise SystemExit(
                    "Usage: render_video.bat <project_name / config.json> [options / Anchor IDs / Scene IDs]\n"
                    "Example: render_video.bat all_or_nothing --list\n"
                    "         render_video.bat --new my_new_song"
                )
    else:
        cand = resolve_project_config(json_arg)
        if cand:
            json_path = cand
        else:
            raise FileNotFoundError(f"Configuration JSON or project not found: {json_arg}")

    ctx = ProjectContext(json_path, profiles_path=Path(cli_profiles) if cli_profiles else None)
    ctx.cli_backend = cli_backend
    ctx.cli_upscale_backend = cli_upscale_backend
    if cli_from_chunk:
        ctx.start_chunk_id = cli_from_chunk
    if cli_renderer is not None:
        ctx.default_anchor_renderer = str(cli_renderer).strip()
    if cli_video_renderer is not None:
        ctx.default_video_renderer = str(cli_video_renderer).strip()
    if cli_resolution is not None:
        ctx.set_resolution(cli_resolution)
    rc = ctx.run_controls

    force_anchors = [str(x) for x in rc.get("force_rerender_anchors", [])]
    force_scenes = [str(x) for x in rc.get("force_rerender_scenes", [])]
    anchors_only = bool(rc.get("anchors_only", False))
    cascade_anchors = bool(rc.get("cascade_anchors", True))
    stitch_only = bool(rc.get("stitch_only", False))
    skip_anchors = bool(rc.get("skip_anchors", False)) or cli_skip_anchors
    activate_ovr: bool | None = None
    sync_only = False
    list_only = False
    dummy_render = (
        bool(sys.modules.get("os", {}).environ.get("DUMMY_RENDER", "0") in ("1", "true", "yes"))
        or bool(rc.get("dummy_render", False))
    )

    valid_scene_ids = {sc["id"].upper() for sc in ctx.scenes}

    for raw in other_tokens:
        t = raw.strip()
        if not t:
            continue
        tu = t.upper()
        if tu in ("--LIST", "-L", "LIST"):
            list_only = True
        elif tu in ("--DUMMY-RENDER", "--DUMMY", "--MOCK", "-M"):
            dummy_render = True
        elif tu in ("--SYNC-HASHES", "SYNC-HASHES"):
            sync_only = True
        elif tu in ("--STITCH-ONLY", "--STITCH", "STITCH"):
            stitch_only = True
        elif tu in ("--ANCHORS-ONLY", "ANCHORS-ONLY", "ANCHORS"):
            anchors_only = True
        elif tu in ("--SKIP-ANCHORS", "SKIP-ANCHORS", "--VIDEO-ONLY", "VIDEO-ONLY"):
            skip_anchors = True
        elif tu in ("--NO-CASCADE", "NO-CASCADE"):
            cascade_anchors = False
        elif tu in ("--NO-STITCH", "NO-STITCH"):
            ctx.no_stitch = True
        elif tu in ("--NO-QUEUE-SYNC", "NO-QUEUE-SYNC"):
            ctx.no_queue_sync = True
        elif tu in ("--ACTIVATE-ANCHORS", "ACTIVATE-ANCHORS"):
            activate_ovr = True
        elif tu in ("--NO-ACTIVATE-ANCHORS", "NO-ACTIVATE-ANCHORS"):
            activate_ovr = False
        elif tu in ("--ALL-ANCHORS", "ALL-ANCHORS"):
            force_anchors.append("ALL")
        elif tu in ("--ALL-SCENES", "ALL-SCENES", "--ALL", "ALL"):
            force_scenes.append("ALL")
        elif tu.startswith("CHAR:"):
            force_anchors.append(t)
        elif any(match_anchor_id(tu, sp.get("filename") or sp.get("id") or "") for sp in ctx.anchors):
            force_anchors.append(tu)
        elif any(_scene_id_matches(tu.split(":", 1)[0], sc_id) for sc_id in valid_scene_ids):
            force_scenes.append(tu)
        else:
            print(f"[Warning] Unrecognized argument '{raw}' (use --list to see valid Anchor/Scene IDs)", flush=True)

    ctx.activate_anchors = activate_ovr if activate_ovr is not None else (not anchors_only)
    return (
        ctx,
        force_anchors,
        force_scenes,
        anchors_only,
        cascade_anchors,
        stitch_only,
        sync_only,
        list_only,
        cli_import_dir,
        skip_anchors,
        dummy_render,
    )


def init_new_project(target_name: str, force: bool = False):
    target_raw = Path(target_name)
    if target_raw.suffix.lower() == ".json":
        slug = target_raw.stem
        parent_dir = target_raw.parent
    else:
        slug = target_raw.name
        parent_dir = target_raw.parent

    if parent_dir == Path(".") or str(parent_dir) in ("", "."):
        project_dir = (WORKSPACE_ROOT / "projects" / slug).resolve()
    else:
        project_dir = (parent_dir / slug).resolve() if not target_raw.name.endswith(".json") else parent_dir.resolve()

    json_path = project_dir / f"{slug}.json"

    if json_path.exists() and not force:
        print(f"\n[Error] Project '{slug}' already exists at {project_dir}!", flush=True)
        print(f"To overwrite, use: render_video.bat --new {slug} --force\n", flush=True)
        sys.exit(1)

    template_candidates = [
        WORKSPACE_ROOT / "project_template.json",
        Path.cwd() / "project_template.json",
    ]
    template_data = None
    for cand in template_candidates:
        if cand.exists():
            try:
                template_data = json.loads(cand.read_text(encoding="utf-8"))
                break
            except Exception:
                pass

    if template_data is None:
        print("[Error] Could not locate 'project_template.json' template.", flush=True)
        sys.exit(1)

    dirs_to_create = [
        project_dir,
        project_dir / "audio",
        project_dir / "references",
        project_dir / "work",
        project_dir / "work" / "anchors",
        project_dir / "work" / "audio",
        project_dir / "work" / "jobs",
        project_dir / "work" / "masks",
        project_dir / "work" / "renders",
        project_dir / "work" / "trimmed",
        project_dir / "work" / "frames",
    ]
    for d in dirs_to_create:
        d.mkdir(parents=True, exist_ok=True)

    audio_readme = project_dir / "audio" / "README.txt"
    if not audio_readme.exists():
        audio_readme.write_text(
            f"Audio Files for Project: {slug}\n"
            "============================================================================\n"
            "Place your song audio files here:\n"
            "  1. master_audio.mp3  - Full song audio used for the final master video\n"
            "  2. lead_vocal.mp3    - Isolated vocal stem used for lipsync alignment\n"
            "  3. backing_track.mp3 - (Optional) Instrumental / backing track\n\n"
            f"Update paths in {slug}.json under 'project.master_audio' and 'project.stems'.\n",
            encoding="utf-8",
        )

    ref_readme = project_dir / "references" / "README.txt"
    if not ref_readme.exists():
        ref_readme.write_text(
            f"Reference Images for Project: {slug}\n"
            "============================================================================\n"
            "Place character reference images and visual style sheets here.\n"
            f"Reference them in {slug}.json under 'models.anchor_shared_settings.image_refs'.\n",
            encoding="utf-8",
        )

    local_bat = project_dir / "render.bat"
    local_bat.write_text(
        "@echo off\n"
        "setlocal\n"
        'cd /d "%~dp0"\n'
        'for %%I in ("%~dp0..\\..") do set "ROOT_DIR=%%~fI"\n'
        f'call "%ROOT_DIR%\\render_video.bat" "%~dp0{slug}.json" %*\n'
        "exit /b %ERRORLEVEL%\n",
        encoding="utf-8",
    )

    clean_name = slug.replace("_", " ").replace("-", " ").title()
    safe_name = re.sub(r"[^\w\-]+", "_", slug).strip("_")

    template_data.setdefault("project", {})["name"] = clean_name
    template_data["project"]["project_dir"] = "."
    template_data["project"]["master_output"] = f"{safe_name}_Master_{{resolution}}_{{fps}}fps.mp4"
    template_data["project"]["master_audio"] = "audio/master_audio.mp3"
    template_data["project"]["stems"] = {}
    template_data["project"]["directories"] = {
        "anchors": "work/anchors",
        "audio_slices": "work/audio",
        "masks": "work/masks",
        "jobs": "work/jobs",
        "renders": "work/renders",
        "trimmed": "work/trimmed",
        "review_strips": "work/frames",
    }
    template_data["profiles_file"] = "model_profiles.json"

    json_path.write_text(json.dumps(template_data, indent=2), encoding="utf-8")

    rel_proj = project_dir.relative_to(WORKSPACE_ROOT) if project_dir.is_relative_to(WORKSPACE_ROOT) else project_dir

    print("\n" + "=" * 76, flush=True)
    print(f"  FRESH PROJECT FOLDER STRUCTURE CREATED: {rel_proj}/", flush=True)
    print("=" * 76, flush=True)
    print(f"  Project Directory : {project_dir}", flush=True)
    print(f"  Configuration     : {json_path.name}", flush=True)
    print(f"  Audio Folder      : {project_dir / 'audio'}", flush=True)
    print(f"  References Folder : {project_dir / 'references'}", flush=True)
    print(f"  Work / Caches     : {project_dir / 'work'}", flush=True)
    print(f"  Local Launcher    : {project_dir / 'render.bat'}", flush=True)
    print("-" * 76, flush=True)
    print("  Next Steps:", flush=True)
    print(f"  1. Place master song audio at: {rel_proj}/audio/master_audio.mp3", flush=True)
    print(f"     (and isolated vocal stem at: {rel_proj}/audio/lead_vocal.mp3)", flush=True)
    print(f"  2. Edit {rel_proj}/{json_path.name} to customize characters and prompts", flush=True)
    print(f"  3. Preview timeline:   render_video.bat {slug} --list", flush=True)
    print(f"  4. Render video:       render_video.bat {slug}", flush=True)
    print(f"     (or inside {rel_proj}/, simply run: render.bat)", flush=True)
    print("=" * 76 + "\n", flush=True)


def _run_upscale_cli(args: list[str]) -> bool:
    """Handles `<config> upscale <scene_id> [--method <method>] [--ai-refiner <ref>] [--film-grain <f>] [--take-id <id>] [--dummy]`."""
    idx = next((i for i, a in enumerate(args) if a.lower() in ("upscale", "--upscale")), -1)
    if idx < 0:
        return False
    remaining = [a for j, a in enumerate(args) if j != idx]
    method, ai_refiner, film_grain, take_id, upscale_backend, scene_tok = "", "", 0.0, None, "", None
    has_method = False
    clean_args = []
    i = 0
    while i < len(remaining):
        tok = remaining[i]
        if tok in ("--method", "-m") and i + 1 < len(remaining):
            method = remaining[i + 1]; has_method = True; i += 2; continue
        if tok.lower().startswith("--method="):
            method = tok.split("=", 1)[1]; has_method = True; i += 1; continue
        if tok in ("--ai-refiner", "--refiner") and i + 1 < len(remaining):
            ai_refiner = remaining[i + 1]; i += 2; continue
        if tok.lower().startswith("--ai-refiner="):
            ai_refiner = tok.split("=", 1)[1]; i += 1; continue
        if tok == "--film-grain" and i + 1 < len(remaining):
            film_grain = float(remaining[i + 1] or 0.0); i += 2; continue
        if tok.lower().startswith("--film-grain="):
            film_grain = float(tok.split("=", 1)[1] or 0.0); i += 1; continue
        if tok in ("--take-id", "--take") and i + 1 < len(remaining):
            take_id = remaining[i + 1]; i += 2; continue
        if tok.lower().startswith("--take-id="):
            take_id = tok.split("=", 1)[1]; i += 1; continue
        if tok in ("--upscale-backend", "--backend") and i + 1 < len(remaining):
            upscale_backend = remaining[i + 1]; i += 2; continue
        if tok.lower().startswith("--upscale-backend=") or tok.lower().startswith("--backend="):
            upscale_backend = tok.split("=", 1)[1]; i += 1; continue
        clean_args.append(tok)
        i += 1
    if not has_method and not ai_refiner and film_grain <= 0:
        method = "flashvsrplus*2"
    ctx, _, force_scenes, _, _, _, _, _, _, _, dummy_render = parse_cli_and_config(clean_args)
    scene_tok = force_scenes[0] if force_scenes else next(
        (t for t in clean_args if not t.startswith("-") and not t.lower().endswith(".json")),
        "",
    )
    if not scene_tok:
        raise SystemExit("Usage: run_overnight_v3.py <config.json> upscale <scene_id> --method <method>")
    from .upscale import upscale_scene_clip

    lazy_session = SessionRouter(ctx)
    try:
        upscale_scene_clip(
            ctx, lazy_session, scene_tok, method,
            take_id=take_id, dummy_render=dummy_render,
            ai_refiner=ai_refiner, film_grain_intensity=film_grain,
            backend=upscale_backend,
        )
    finally:
        lazy_session.close()
    return True


def run_pipeline_command(args: list[str], router_factory=None) -> None:
    """Executes one CLI pipeline invocation, optionally reusing a persistent `router_factory(ctx)`."""
    for i, a in enumerate(args):
        if a.lower() in ("--new", "new", "--init", "init"):
            force = any(x.lower() in ("--force", "-f") for x in args)
            remaining = [x for j, x in enumerate(args) if j != i and not x.startswith("-")]
            target = remaining[0] if remaining else "new_project.json"
            init_new_project(target, force=force)
            return

    if _run_upscale_cli(args):
        return

    from .duet_roi import run_repair_lipsync_cli
    if run_repair_lipsync_cli(args):
        return

    from .clip_import import run_import_clip_cli
    if run_import_clip_cli(args):
        return

    t_start = time.time()
    (
        ctx,
        force_anchors,
        force_scenes,
        anchors_only,
        cascade_anchors,
        stitch_only,
        sync_only,
        list_only,
        cli_import_dir,
        skip_anchors,
        dummy_render,
    ) = parse_cli_and_config(args)

    if list_only:
        print_catalog(ctx)
        return

    print(f"[Config] Loaded project '{ctx.project_name}' from: {ctx.json_path}", flush=True)
    state = ctx.load_state_hashes()
    own_router = router_factory is None
    lazy_session = SessionRouter(ctx) if own_router else router_factory(ctx)

    if sync_only:
        run_stage1_anchors(ctx, lazy_session, state, [], sync_only=True)
        run_stage2_scenes(ctx, lazy_session, state, [], set(), sync_only=True)
        print(f"[Sync] Baseline {ctx.state_hash_file} synced with current JSON state.", flush=True)
        return

    if stitch_only:
        print("\n[Stitch] Immediate master restitch requested. Skipping anchor and audio prep...", flush=True)
        timeline_file = ctx.jobs_dir / "v3_timeline.json"
        existing_meta_by_id: dict[str, dict] = {}
        if timeline_file.is_file():
            try:
                loaded_meta = json.loads(timeline_file.read_text(encoding="utf-8"))
                if isinstance(loaded_meta, list):
                    existing_meta_by_id = {str(e.get("id")): e for e in loaded_meta if isinstance(e, dict) and e.get("id")}
            except Exception:
                pass
        scene_meta = []
        scene_renders = state.setdefault("scene_renders", {})
        from .upscale import resolve_scene_canonical_stem
        for sc in ctx.scenes:
            sid = sc["id"]
            prev_entry = existing_meta_by_id.get(sid, {})
            start = float(sc["start"])
            end = float(sc["end"])
            edit_dur = round(end - start, 3)
            mode = sc.get("mode", "solo")
            _, vrspec = ctx.resolve_video_renderer(sc)
            res_str = ctx.resolve_scene_resolution(sc, vrspec)
            c_stem, _, _ = resolve_scene_canonical_stem(sc, ctx.renders_dir, res_str)
            cand_mp4 = f"{c_stem}.mp4"
            prev_clip = str(prev_entry.get("clip", "") or "")
            out_clip = cand_mp4 if ((ctx.renders_dir / cand_mp4).exists() or not (prev_clip and (ctx.renders_dir / prev_clip).exists())) else prev_clip
            r_info = scene_renders.get(Path(out_clip).stem)
            r_start = float(r_info["render_start"]) if (r_info and "render_start" in r_info) else float(prev_entry.get("render_start", start))
            r_end = float(r_info["render_end"]) if (r_info and "render_end" in r_info) else float(prev_entry.get("render_end", end))
            scene_meta.append({
                **prev_entry,
                "id": sid, "start": start, "end": end, "dur": edit_dur, "mode": mode,
                "clip": out_clip, "render_start": r_start, "render_end": r_end,
                "anchor": sc.get("anchor", prev_entry.get("anchor")),
            })
        try:
            timeline_file.write_text(json.dumps(scene_meta, indent=2), encoding="utf-8")
        except Exception:
            pass
        ok = run_stage3_assemble_master(ctx, scene_meta)
        if not ok:
            print("\n[Stitch Error] Failed to update master video (file locked or assembly failed).", flush=True)
            sys.exit(1)
        print(f"\n[Stitch] Master video restitched in {time.time() - t_start:.1f}s.", flush=True)
        return

    imported_anchors: set[str] = set()
    try:
        if cli_import_dir:
            imported_anchors = import_anchors_from_dir(ctx, cli_import_dir, state)

        char_ref_tokens = [tok[5:] for tok in force_anchors if tok.upper().startswith("CHAR:")]
        stage1_force = [tok for tok in force_anchors if not tok.upper().startswith("CHAR:")]
        if char_ref_tokens:
            from .anchor_takes import run_character_ref_generation
            for cr_tok in char_ref_tokens:
                run_character_ref_generation(ctx, lazy_session, cr_tok, dummy_render=dummy_render)

        if skip_anchors or (force_scenes and not stage1_force) or (char_ref_tokens and not stage1_force):
            missing_req = collect_missing_scene_anchors(ctx, force_scenes) if not (anchors_only or char_ref_tokens) else []
            if missing_req:
                print(f"\n[Anchors] Auto-generating {len(missing_req)} missing Stage 1 anchor(s) required for scene render: {', '.join(missing_req)}", flush=True)
                regen_anchors = run_stage1_anchors(ctx, lazy_session, state, missing_req, dummy_render=dummy_render, emit_queue_tags=False).union(imported_anchors)
                print("[ANCHORS_UPDATED]", flush=True)
            else:
                if not char_ref_tokens:
                    print("\n[Anchors] Skipping Stage 1 anchor checks (single-scene render mode).", flush=True)
                regen_anchors = set(imported_anchors)
        else:
            regen_anchors = run_stage1_anchors(
                ctx, lazy_session, state, stage1_force, dummy_render=dummy_render,
                auto_activate=getattr(ctx, "activate_anchors", True),
            ).union(imported_anchors)

        if anchors_only:
            write_engine_status(ctx, {"state": "idle"}, backend=getattr(ctx, "cli_backend", "") or None)
            print(f"\n[Anchors-Only Mode] Finished anchor processing in {time.time() - t_start:.1f}s.", flush=True)
            if not getattr(ctx, "activate_anchors", True):
                print(f"New anchor takes archived in {ctx.anchors_dir / 'takes'} for review (not yet active).", flush=True)
            else:
                print(f"Preview your updated anchors in: {ctx.anchors_dir}", flush=True)
            return

        scene_meta = run_stage2_scenes(
            ctx,
            lazy_session,
            state,
            force_scenes,
            regen_anchors,
            cascade_anchors=cascade_anchors,
            stitch_only=stitch_only,
            dummy_render=dummy_render,
            no_queue_sync=bool(force_scenes) or getattr(ctx, "no_queue_sync", False),
            no_stitch=getattr(ctx, "no_stitch", False),
        )
        if not getattr(ctx, "no_stitch", False):
            run_stage3_assemble_master(ctx, scene_meta)
        if not (force_scenes or getattr(ctx, "no_queue_sync", False)):
            write_engine_status(ctx, {"state": "idle"}, backend=getattr(ctx, "cli_backend", "") or None)
        print(f"\nPipeline finished in {(time.time() - t_start) / 60:.1f} minutes.", flush=True)
    finally:
        if own_router:
            lazy_session.close()


def main():
    args = sys.argv[1:]
    if "--local-worker" in args:
        from .local_worker import run_local_worker_loop
        run_local_worker_loop(run_args_fn=run_pipeline_command)
        return
    run_pipeline_command(args)
