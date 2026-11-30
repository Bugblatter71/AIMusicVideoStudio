"""Generate crisp annotated UI screenshots for Studio Help Center & Contextual Guides.

Spins up an isolated ephemeral Studio HTTP server & demo project in a temp folder
(never touching user projects), renders stylized demo artwork/clips/takes/checkpoints,
drives the live Studio UI in Playwright Chromium, injects numbered callout pins over
the actual live DOM widgets, and writes clean PNGs to work/ui/static/help_img/.

Run outside Windows sandbox:
  python tests/generate_help_images.py
"""

from __future__ import annotations

import json
import math
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import wave
from http.server import ThreadingHTTPServer
from pathlib import Path

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
WORK_DIR = WORKSPACE_ROOT / "work"
if str(WORK_DIR) not in sys.path:
    sys.path.insert(0, str(WORK_DIR))

from pipeline.anchor_takes import archive_anchor_take_file  # noqa: E402
from pipeline.context import ProjectContext  # noqa: E402
from pipeline.media_utils import resolve_ffmpeg_path  # noqa: E402
from pipeline.stage2_hashes import compute_project_task_hashes  # noqa: E402
from pipeline.takes import after_scene_render, before_scene_render, create_project_checkpoint  # noqa: E402
from ui import server  # noqa: E402
from ui.server_routes import StudioRequestHandler  # noqa: E402

OUT_DIR = WORK_DIR / "ui" / "static" / "help_img"


def _write_music_wav(path: Path, duration_s: float = 20.0, sr: int = 16000, phase_bias: float = 1.0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_samples = int(duration_s * sr)
    frames = bytearray()
    for i in range(n_samples):
        t = i / sr
        beat = abs(math.sin(math.pi * t * 1.85)) ** 0.55
        phrase = 0.35 + 0.65 * abs(math.sin(math.pi * t * 0.23 * phase_bias))
        env = min(1.0, beat * phrase)
        val = int(max(-1.0, min(1.0, env * (0.65 * math.sin(2 * math.pi * 220 * t) + 0.35 * math.sin(2 * math.pi * 440 * t)))) * 26000)
        frames.extend(struct.pack("<h", val))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(frames))


def _svg_data_url(svg: str) -> str:
    import urllib.parse
    return "data:image/svg+xml;charset=utf-8," + urllib.parse.quote(svg)


def _render_svg_image(page, svg: str, out_path: Path, width: int = 960, height: int = 540, img_type: str = "jpeg") -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    page.set_viewport_size({"width": width, "height": height})
    page.set_content(f"<!DOCTYPE html><html><body style='margin:0;padding:0;overflow:hidden;background:#050811;'><img src=\"{_svg_data_url(svg)}\" style='width:{width}px;height:{height}px;display:block;'></body></html>")
    page.screenshot(path=str(out_path), type=img_type, quality=92 if img_type == "jpeg" else None)


def _stage_svg(title: str, sub: str, c1: str, c2: str, c3: str, dual: bool = False, portrait: bool = False, white_bg: bool = False) -> str:
    w, h = (768, 768) if portrait else (960, 540)
    bg = "#ffffff" if white_bg else f"url(#bg)"
    sil2 = "" if not dual else f"""
      <ellipse cx="670" cy="490" rx="140" ry="30" fill="{c3}" opacity="0.32"/>
      <circle cx="675" cy="185" r="54" fill="{c3}" opacity="0.88"/>
      <path d="M565 540 C565 360 785 360 785 540 Z" fill="#1e293b" stroke="{c3}" stroke-width="5"/>
      <line x1="620" y1="265" x2="620" y2="540" stroke="#fbbf24" stroke-width="6"/>
      <rect x="608" y="245" width="24" height="36" rx="8" fill="#fbbf24"/>
    """
    lx = "290" if dual else ("384" if portrait else "480")
    ly = "185" if dual else ("255" if portrait else "180")
    sx1 = int(lx) - 125
    sx2 = int(lx) + 125
    mx = int(lx) + (55 if not portrait else 85)
    stage_glow = "" if white_bg else f"""
      <ellipse cx="{lx}" cy="{h - 40}" rx="220" ry="42" fill="{c2}" opacity="0.28"/>
      <polygon points="{lx},0 {sx1 - 120},{h} {sx2 + 120},{h}" fill="url(#beam)" opacity="0.34"/>
      <text x="36" y="48" fill="#e2e8f0" font-family="Segoe UI,sans-serif" font-size="24" font-weight="700" opacity="0.82">{title}</text>
      <text x="36" y="76" fill="#94a3b8" font-family="Segoe UI,sans-serif" font-size="14">{sub}</text>
    """
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}">
      <defs>
        <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1"><stop offset="0%" stop-color="{c1}"/><stop offset="100%" stop-color="#050811"/></linearGradient>
        <linearGradient id="beam" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="{c2}" stop-opacity="0.75"/><stop offset="100%" stop-color="{c2}" stop-opacity="0"/></linearGradient>
      </defs>
      <rect width="{w}" height="{h}" fill="{bg}"/>
      {stage_glow}
      <circle cx="{lx}" cy="{ly}" r="58" fill="{c2}" opacity="0.92"/>
      <path d="M{sx1} {h} C{sx1} {int(ly)+125} {sx2} {int(ly)+125} {sx2} {h} Z" fill="#0f172a" stroke="{c2}" stroke-width="5"/>
      <line x1="{mx}" y1="{int(ly)+70}" x2="{mx}" y2="{h}" stroke="#e2e8f0" stroke-width="6"/>
      <rect x="{mx-12}" y="{int(ly)+48}" width="24" height="36" rx="8" fill="#cbd5e1"/>
      {sil2}
    </svg>"""


def _make_clip_and_strip(ffmpeg_bin: Path, mp4_path: Path, strip_path: Path | None, duration_s: float, img_src: Path) -> None:
    mp4_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            str(ffmpeg_bin), "-y",
            "-loop", "1", "-i", str(img_src),
            "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono",
            "-t", f"{duration_s:.2f}",
            "-vf", "scale=640:360:force_original_aspect_ratio=decrease,pad=640:360:(ow-iw)/2:(oh-ih)/2,format=yuv420p",
            "-c:v", "libx264", "-r", "24", "-c:a", "aac", "-shortest",
            str(mp4_path),
        ],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    if mp4_path.stat().st_size <= 55000:
        with open(mp4_path, "ab") as f:
            f.write(b"\x00" * (60000 - mp4_path.stat().st_size))
    if strip_path is not None:
        strip_path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                str(ffmpeg_bin), "-y",
                "-i", str(img_src),
                "-vf", "scale=192:108,tile=5x1",
                str(strip_path),
            ],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )


def _build_demo_project(page, root_dir: Path) -> tuple[Path, Path, str]:
    slug = "demo_help_studio"
    projects_dir = root_dir / "projects"
    backup_dir = root_dir / "backup"
    proj_dir = projects_dir / slug
    for sub in ("audio", "references", "work/anchors", "work/anchor_sources", "work/audio", "work/masks", "work/jobs", "work/renders", "work/trimmed", "work/frames"):
        (proj_dir / sub).mkdir(parents=True, exist_ok=True)
    backup_dir.mkdir(parents=True, exist_ok=True)

    _write_music_wav(proj_dir / "audio" / "master_audio.wav", duration_s=20.0, phase_bias=1.0)
    _write_music_wav(proj_dir / "audio" / "lead_vocal.wav", duration_s=20.0, phase_bias=1.4)
    _write_music_wav(proj_dir / "audio" / "backing_vocal.wav", duration_s=20.0, phase_bias=2.1)

    a01_t1 = proj_dir / "work" / "anchors" / "A01_Elena_Spot.jpg"
    a01_t2 = proj_dir / "work" / "anchor_sources" / "tmp_a01_t2.jpg"
    a01_t3 = proj_dir / "work" / "anchor_sources" / "tmp_a01_t3.jpg"
    a02_p = proj_dir / "work" / "anchors" / "A02_Duet_Stage.jpg"
    a02_t2 = proj_dir / "work" / "anchor_sources" / "tmp_a02_t2.jpg"
    a03_p = proj_dir / "work" / "anchors" / "A03_Chorus_Wide.jpg"
    a04_p = proj_dir / "work" / "anchors" / "A04_Synth_Outro.jpg"
    ref_elena_raw = proj_dir / "references" / "elena_stage_raw.png"
    ref_elena_cut = proj_dir / "references" / "elena_stage_cutout.png"
    ref_marcus = proj_dir / "references" / "marcus_suit.png"
    src_bg = proj_dir / "work" / "anchor_sources" / "Stage_Lighting_Ref.jpg"

    _render_svg_image(page, _stage_svg("A01 · Spotlight Solo", "Warm rim light • Elena", "#1e1b4b", "#38bdf8", "#f472b6"), a01_t1)
    _render_svg_image(page, _stage_svg("A01 · Take 2 Amber", "Alternate golden key", "#3b1708", "#f59e0b", "#38bdf8"), a01_t2)
    _render_svg_image(page, _stage_svg("A01 · Take 3 Magenta", "Alternate violet haze", "#3b0764", "#ec4899", "#38bdf8"), a01_t3)
    _render_svg_image(page, _stage_svg("A02 · Two-Pass Duet", "Left Blue + Right Rose", "#0f172a", "#38bdf8", "#ec4899", dual=True), a02_p)
    _render_svg_image(page, _stage_svg("A02 · Alt Duet", "Warm amber & cyan balance", "#1e293b", "#60a5fa", "#f43f5e", dual=True), a02_t2)
    _render_svg_image(page, _stage_svg("A03 · Chorus Wide", "Ensemble soundstage", "#064e3b", "#34d399", "#38bdf8", dual=True), a03_p)
    _render_svg_image(page, _stage_svg("A04 · Synth Outro", "Silhouette haze outro", "#172554", "#818cf8", "#c084fc"), a04_p)
    _render_svg_image(page, _stage_svg("Elena Portrait", "Raw Stage Portrait", "#311042", "#c084fc", "#38bdf8", portrait=True), ref_elena_raw, width=768, height=768, img_type="png")
    _render_svg_image(page, _stage_svg("Elena Cutout", "White MSR Clean Cutout", "#ffffff", "#c084fc", "#38bdf8", portrait=True, white_bg=True), ref_elena_cut, width=768, height=768, img_type="png")
    _render_svg_image(page, _stage_svg("Marcus Ref", "Formal Tux & Brass Mic", "#0c1b33", "#38bdf8", "#fbbf24", portrait=True), ref_marcus, width=768, height=768, img_type="png")
    _render_svg_image(page, _stage_svg("Lighting Reference", "Cool stage haze & truss", "#0f172a", "#38bdf8", "#22d3ee"), src_bg)

    anchors = [
        {"id": "A01", "filename": "A01_Elena_Spot.jpg", "seed": 4101, "gen_count": 2, "prompt": "Cinematic 16:9 still frame, @elena_stage standing under sapphire spotlight with wireless condenser mic"},
        {"id": "A02", "filename": "A02_Duet_Stage.jpg", "seed": 4201, "gen_count": 2, "prompt": "Wide 16:9 shot, @marcus on the left and @elena_stage on the right inside contrasting blue and rose stage beams"},
        {"id": "A03", "filename": "A03_Chorus_Wide.jpg", "seed": 4301, "prompt": "Full concert chorus wide shot from front-row tripod, rhythmic strobe rays across drum risers"},
        {"id": "A04", "filename": "A04_Synth_Outro.jpg", "seed": 4401, "prompt": "Moody closing silhouette frame of performers bathed in deep indigo fog"},
    ]
    scenes = [
        {
            "id": "S01", "start": 0.0, "end": 5.2, "mode": "solo", "stem": "lead_vocal",
            "anchor": "A01_Elena_Spot.jpg", "seed": 8201,
            "prompt": "For the target video, at 0.00 seconds into the target video, <Picture 1> (from [Shot 1]) is fully referenced.\nintegrated_multimodal_description: [Shot 1] Continue directly from <Picture 1>. @elena_stage sings softly into the mic until <Chorus Drop> when stage beams brighten.\noverall_soundscape: Studio room tone under lead vocal.\nnon_diegetic_music: N/A",
        },
        {
            "id": "S02", "start": 5.2, "end": 11.8, "mode": "duet_method_b", "split_x": 0.48,
            "anchor": "A02_Duet_Stage.jpg",
            "stem_m": "lead_vocal", "stem_f": "backing_vocal", "seed_m": 8301, "seed_f": 8302,
            "pass2_roi_mode": "half_split", "renderer_f": 1, "backend_f": "local",
            "prompt_m": "For the target video, at 0.00 seconds into the target video, <Picture 1> (from [Shot 1]) is fully referenced.\nintegrated_multimodal_description: [Shot 1] Continue directly from <Picture 1>. On the left side, @marcus sings powerfully toward center until <Harmony Hit>.\noverall_soundscape: Studio room tone and left vocal.\nnon_diegetic_music: N/A",
            "prompt_f": "For the target video, at 0.00 seconds into the target video, <Picture 1> (from [Shot 1]) is fully referenced.\nintegrated_multimodal_description: [Shot 1] Continue directly from <Picture 1>. On the right side, @elena_stage answers in crisp three-part harmony with synchronized lip movements.\noverall_soundscape: Studio room tone and harmony vocal.\nnon_diegetic_music: N/A",
        },
        {
            "id": "S03", "start": 11.8, "end": 16.5, "mode": "duet_method_a", "stem_m": "lead_vocal", "stem_f": "backing_vocal",
            "anchor": "A03_Chorus_Wide.jpg", "anchor_end": "A04_Synth_Outro.jpg", "seed": 8401,
            "prompt": "For the target video, at 0.00 seconds into the target video, <Picture 1> (from [Shot 1]) is fully referenced.\nintegrated_multimodal_description: [Shot 1] Continue seamlessly from <Picture 1> and transition smoothly into <Picture 2> by the end of the shot. Full-stage chorus duet.\noverall_soundscape: Live stereo duet vocals and stage acoustics.\nnon_diegetic_music: N/A",
        },
        {
            "id": "S04", "start": 16.5, "end": 20.0, "mode": "silent_locked", "stem": "silent",
            "anchor": "A04_Synth_Outro.jpg", "seed": 8501,
            "prompt": "For the target video, at 0.00 seconds into the target video, <Picture 1> (from [Shot 1]) is fully referenced.\nintegrated_multimodal_description: [Shot 1] Continue directly from <Picture 1>. Slow atmospheric crane pullback across swirling fog, no singing.\noverall_soundscape: Quiet room tone and fading synth reverb.\nnon_diegetic_music: N/A",
        },
    ]

    cfg = {
        "project": {
            "name": "Midnight Horizon (Demo)",
            "project_dir": ".",
            "master_audio": "audio/master_audio.wav",
            "stems": {"lead_vocal": "audio/lead_vocal.wav", "backing_vocal": "audio/backing_vocal.wav"},
            "master_output": "{project_name}_Master_{resolution}_{fps}fps.mp4",
            "master_resolution": "1920x1080",
            "master_scale_algorithm": "lanczos",
            "master_sharpen": 0.25,
            "progressive_stitch_mode": "always_master",
            "fps": 24,
            "total_duration": 20.0,
            "fade_out_last_scene_seconds": 2.0,
            "render_overlap_seconds": 0,
            "directories": {
                "anchors": "work/anchors", "audio_slices": "work/audio", "masks": "work/masks",
                "jobs": "work/jobs", "renders": "work/renders", "trimmed": "work/trimmed", "review_strips": "work/frames",
            },
        },
        "models": {
            "default_anchor_renderer": 3,
            "default_video_renderer": 1,
            "default_video_resolution": 4,
            "video_shared_settings": {"negative_prompt": "blurry faces, extra limbs, camera shake, unintended split screen", "spatial_upsampling": "flashvsrplus*2"},
            "anchor_shared_settings": {"resolution": "1664x960", "image_refs": ["work/anchor_sources/Stage_Lighting_Ref.jpg"]},
        },
        "variables": {"STAGE_STYLE": "sapphire and neon magenta concert lighting"},
        "markers": [
            {"id": "M01", "name": "Intro Swell", "time": 1.6, "color": "#38bdf8"},
            {"id": "M02", "name": "Chorus Drop", "time": 5.2, "color": "#f59e0b"},
            {"id": "M03", "name": "Harmony Hit", "time": 8.4, "color": "#ec4899"},
            {"id": "M04", "name": "Bridge Pullback", "time": 16.5, "color": "#a855f7"},
        ],
        "characters": {
            "elena": {
                "id": "elena", "name": "Elena Vance", "kind": "character", "default_look": "stage",
                "avatar": "references/elena_stage_raw.png",
                "physical_traits": "28-year-old female lead vocalist with silver shoulder-length hair",
                "looks": {
                    "stage": {
                        "tag": "@elena_stage", "name": "Stage Spotlight",
                        "description": "metallic sapphire jacket and silver jewelry under stage lights",
                        "image_refs": ["references/elena_stage_raw.png"],
                        "generated_takes": [
                            {"take_id": "char_t01", "rel_path": "references/elena_stage_raw.png", "seed": 1101, "resolution": "768x768", "created_at": 1700000100},
                            {"take_id": "char_t02", "rel_path": "references/elena_stage_cutout.png", "seed": 1102, "resolution": "768x768", "created_at": 1700000200},
                        ],
                        "ref_masks": {
                            "references/elena_stage_raw.png": {"cutout_rel": "references/elena_stage_cutout.png", "premasked_white": True},
                        },
                    },
                    "backstage": {
                        "tag": "@elena_backstage", "name": "Backstage Acoustic",
                        "description": "casual dark denim jacket with acoustic headphones", "image_refs": [],
                    },
                },
            },
            "marcus": {
                "id": "marcus", "name": "Marcus Cole", "kind": "character", "default_look": "default",
                "avatar": "references/marcus_suit.png",
                "physical_traits": "31-year-old baritone vocalist in tailored black velvet tuxedo",
                "looks": {
                    "default": {"tag": "@marcus", "name": "Velvet Tux", "description": "tailored velvet jacket with brass lapel pin", "image_refs": ["references/marcus_suit.png"]},
                },
            },
        },
        "anchors": anchors,
        "scenes": scenes,
    }
    cfg_path = proj_dir / f"{slug}.json"
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    # Archive anchor takes for A01 and A02 so Gallery & Lightbox show multiple rich cards
    archive_anchor_take_file(proj_dir / "work" / "anchors", proj_dir, "A01", a01_t2, {"seed": 4102, "prompt": anchors[0]["prompt"]}, seed=4102, model_type="qwen_image_2512", resolution="1664x960", make_active=False, image_refs=["references/elena_stage_cutout.png"])
    archive_anchor_take_file(proj_dir / "work" / "anchors", proj_dir, "A01", a01_t3, {"seed": 4103, "prompt": anchors[0]["prompt"]}, seed=4103, model_type="qwen_image_2512", resolution="1664x960", make_active=False, image_refs=["references/elena_stage_cutout.png"])
    archive_anchor_take_file(proj_dir / "work" / "anchors", proj_dir, "A01", a01_t1, {"seed": 4101, "prompt": anchors[0]["prompt"]}, seed=4101, model_type="qwen_image_2512", resolution="1664x960", make_active=True, image_refs=["references/elena_stage_cutout.png", "work/anchor_sources/Stage_Lighting_Ref.jpg"])
    archive_anchor_take_file(proj_dir / "work" / "anchors", proj_dir, "A02", a02_t2, {"seed": 4202, "prompt": anchors[1]["prompt"]}, seed=4202, model_type="qwen_image_2512", resolution="1664x960", make_active=False, image_refs=["references/marcus_suit.png", "references/elena_stage_cutout.png"])
    archive_anchor_take_file(proj_dir / "work" / "anchors", proj_dir, "A02", a02_p, {"seed": 4201, "prompt": anchors[1]["prompt"]}, seed=4201, model_type="qwen_image_2512", resolution="1664x960", make_active=True, image_refs=["references/marcus_suit.png", "references/elena_stage_cutout.png"])
    a01_t2.unlink(missing_ok=True); a01_t3.unlink(missing_ok=True); a02_t2.unlink(missing_ok=True)

    # Render synthetic MP4s, filmstrips & takes for S01 and S02
    ffmpeg_bin = resolve_ffmpeg_path(WORKSPACE_ROOT, "", None)
    s01_mp4 = proj_dir / "work" / "renders" / "S01_solo.mp4"
    s01_strip = proj_dir / "work" / "frames" / "S01_strip.jpg"
    _make_clip_and_strip(ffmpeg_bin, s01_mp4, s01_strip, 5.2, a01_t1)

    s02_p1_mp4 = proj_dir / "work" / "renders" / "S02_Pass1_Left.mp4"
    _make_clip_and_strip(ffmpeg_bin, s02_p1_mp4, None, 6.6, a02_p)

    s02_p2_mp4 = proj_dir / "work" / "renders" / "S02_Pass2_Final.mp4"
    s02_strip = proj_dir / "work" / "frames" / "S02_strip.jpg"
    _make_clip_and_strip(ffmpeg_bin, s02_p2_mp4, s02_strip, 6.6, a02_p)

    master_mp4 = proj_dir / "Midnight_Horizon_Demo_Master_1920x1080_24fps.mp4"
    _make_clip_and_strip(ffmpeg_bin, master_mp4, None, 20.0, a02_p)

    ctx = ProjectContext(cfg_path)
    st_hashes = compute_project_task_hashes(ctx)
    state_json = proj_dir / "work" / "jobs" / "state_hashes.json"
    state_json.write_text(json.dumps({"version": 1, "tasks": st_hashes, "task_hashes": st_hashes, "anchor_file_hashes": {}}, indent=2), encoding="utf-8")

    # Seed S01 take + 2 historical takes on S02 Pass 2
    after_scene_render(ctx, scenes[0], None, "S01_solo", s01_mp4, st_hashes.get("S01_solo", "h_s01_a"), {"seed": 8201, "prompt": scenes[0]["prompt"], "resolution": "1344x768", "video_length": 125, "model_type": "minimax_h3"}, 42.3, {"anchor_file_hashes": {}})

    after_scene_render(ctx, scenes[1], 1, "S02_Pass1_Left", s02_p1_mp4, st_hashes.get("S02_Pass1_Left", "h_s02_p1"), {"seed": 8301, "prompt": scenes[1]["prompt_m"], "resolution": "1344x768", "video_length": 159, "model_type": "minimax_h3"}, 51.0, {"anchor_file_hashes": {}})
    after_scene_render(ctx, scenes[1], 2, "S02_Pass2_Final", s02_p2_mp4, "h_s02_p2_draft1", {"seed": 8300, "prompt": scenes[1]["prompt_f"], "resolution": "960x544", "video_length": 159, "model_type": "minimax_h3"}, 38.4, {"anchor_file_hashes": {}}, preserve_existing_active=False)
    after_scene_render(ctx, scenes[1], 2, "S02_Pass2_Final", s02_p2_mp4, st_hashes.get("S02_Pass2_Final", "h_s02_p2_cur"), {"seed": 8302, "prompt": scenes[1]["prompt_f"], "resolution": "1344x768", "video_length": 159, "model_type": "minimax_h3"}, 48.2, {"anchor_file_hashes": {}}, preserve_existing_active=False)

    create_project_checkpoint(proj_dir, cfg_path, name="Before Duet Timing Edit", trigger="manual", note="Baseline chorus anchors & S01-S02 takes")
    time.sleep(1.05)
    create_project_checkpoint(proj_dir, cfg_path, name="Auto: Pre-Render S01-S04 Batch", trigger="pre_render", note="Auto snapshot before Stage 2 run")

    return proj_dir, cfg_path, slug


ANNOTATOR_JS = r"""
(() => {
  window.__mvgClearCallouts = () => {
    document.getElementById("__mvgHelpAnnLayer")?.remove();
  };
  window.__mvgAnnotate = (clipBox, pins) => {
    window.__mvgClearCallouts();
    const toast = document.getElementById("toastMessage");
    if (toast) toast.style.display = "none";

    const layer = document.createElement("div");
    layer.id = "__mvgHelpAnnLayer";
    layer.style.cssText = "position:fixed;inset:0;pointer-events:none;z-index:2147483640;";
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("width", String(window.innerWidth));
    svg.setAttribute("height", String(window.innerHeight));
    svg.style.cssText = "position:fixed;inset:0;width:100%;height:100%;pointer-events:none;overflow:visible;";
    layer.appendChild(svg);

    const cx0 = clipBox ? clipBox.x + 14 : 14;
    const cy0 = clipBox ? clipBox.y + 14 : 14;
    const cx1 = clipBox ? clipBox.x + clipBox.width - 14 : window.innerWidth - 14;
    const cy1 = clipBox ? clipBox.y + clipBox.height - 14 : window.innerHeight - 14;
    const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

    (pins || []).forEach((p) => {
      let rect = p.rect || null;
      if (!rect && p.selector) {
        const el = document.querySelector(p.selector);
        if (!el) return;
        rect = el.getBoundingClientRect();
        if (!rect || rect.width === 0 || rect.height === 0) return;
      }
      if (!rect) return;

      // By default attach connector to edge matching `pos` instead of center text!
      const edgeMap = {
        top: [0.5, 0.0], bottom: [0.5, 1.0], left: [0.0, 0.5], right: [1.0, 0.5],
        tl: [0.08, 0.08], tr: [0.92, 0.08], bl: [0.08, 0.92], br: [0.92, 0.92], center: [0.5, 0.5],
      };
      const [defTx, defTy] = edgeMap[p.pos || "center"] || [0.5, 0.5];
      const tpx = rect.left + rect.width * (p.tx !== undefined ? p.tx : defTx);
      const tpy = rect.top + rect.height * (p.ty !== undefined ? p.ty : defTy);
      let bx = tpx + (p.dx ?? 0);
      let by = tpy + (p.dy ?? 0);
      if (p.dx === undefined && p.dy === undefined) {
        if (p.pos === "top") by -= 18;
        else if (p.pos === "bottom") by += 18;
        else if (p.pos === "left") bx -= 18;
        else if (p.pos === "right") bx += 18;
        else if (p.pos === "tl") { bx -= 12; by -= 12; }
        else if (p.pos === "tr") { bx += 12; by -= 12; }
        else if (p.pos === "bl") { bx -= 12; by += 12; }
        else if (p.pos === "br") { bx += 12; by += 12; }
      }
      bx = clamp(bx, cx0 + 12, cx1 - 12);
      by = clamp(by, cy0 + 12, cy1 - 12);

      if (p.outline !== false) {
        const ring = document.createElementNS("http://www.w3.org/2000/svg", "rect");
        ring.setAttribute("x", String(rect.left - 2));
        ring.setAttribute("y", String(rect.top - 2));
        ring.setAttribute("width", String(rect.width + 4));
        ring.setAttribute("height", String(rect.height + 4));
        ring.setAttribute("rx", "6");
        ring.setAttribute("fill", "none");
        ring.setAttribute("stroke", p.amber ? "rgba(251,191,36,0.72)" : "rgba(56,189,248,0.65)");
        ring.setAttribute("stroke-width", "1.5");
        ring.setAttribute("stroke-dasharray", "4 3");
        svg.appendChild(ring);
      }

      if (Math.hypot(bx - tpx, by - tpy) > 8) {
        const line = document.createElementNS("http://www.w3.org/2000/svg", "line");
        line.setAttribute("x1", String(bx)); line.setAttribute("y1", String(by));
        line.setAttribute("x2", String(tpx)); line.setAttribute("y2", String(tpy));
        line.setAttribute("stroke", p.amber ? "#fbbf24" : "#38bdf8");
        line.setAttribute("stroke-width", "2.2");
        svg.appendChild(line);

        const dot = document.createElementNS("http://www.w3.org/2000/svg", "circle");
        dot.setAttribute("cx", String(tpx)); dot.setAttribute("cy", String(tpy)); dot.setAttribute("r", "3.5");
        dot.setAttribute("fill", p.amber ? "#fbbf24" : "#38bdf8");
        dot.setAttribute("stroke", "#020617"); dot.setAttribute("stroke-width", "1.2");
        svg.appendChild(dot);
      }

      const badge = document.createElement("div");
      badge.textContent = String(p.num);
      const fill = p.amber ? "#fbbf24" : "#38bdf8";
      badge.style.cssText = `position:fixed;left:${bx - 12}px;top:${by - 12}px;width:24px;height:24px;border-radius:999px;background:${fill};color:#020617;border:2px solid #ffffff;font:800 12.5px/20px system-ui,Segoe UI,sans-serif;text-align:center;box-shadow:0 3px 10px rgba(0,0,0,0.9);`;
      layer.appendChild(badge);
    });

    document.body.appendChild(layer);
  };
})();
"""


def _shot(page, name: str, clip: dict | None, pins: list[dict]) -> None:
    page.evaluate("""async () => {
      await Promise.all(Array.from(document.images).map((im) => im.complete ? null : new Promise((r) => { im.onload = r; im.onerror = r; setTimeout(r, 800); })));
    }""")
    page.evaluate(ANNOTATOR_JS)
    page.evaluate("([c, p]) => window.__mvgAnnotate(c, p)", [clip, pins])
    page.wait_for_timeout(120)
    out = OUT_DIR / f"{name}.png"
    if clip:
        page.screenshot(path=str(out), clip=clip)
    else:
        page.screenshot(path=str(out))
    page.evaluate("() => window.__mvgClearCallouts()")


def _clip_of(page, selector: str, pad: int = 8) -> dict:
    r = page.evaluate("""([s, p]) => {
      const el = document.querySelector(s);
      if (!el) return null;
      const b = el.getBoundingClientRect();
      const x = Math.max(0, b.left - p), y = Math.max(0, b.top - p);
      return { x, y, width: Math.min(window.innerWidth - x, b.width + p * 2), height: Math.min(window.innerHeight - y, b.height + p * 2) };
    }""", [selector, pad])
    assert r, f"Missing element for screenshot clip: {selector}"
    return r


def _launch_browser(pw):
    exe = Path(pw.chromium.executable_path)
    if exe.is_file():
        return pw.chromium.launch(headless=True)
    for ch in ("chrome", "msedge"):
        try:
            return pw.chromium.launch(channel=ch, headless=True)
        except Exception:
            continue
    raise RuntimeError("No Chromium, Chrome, or Edge browser available.")


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    from playwright.sync_api import sync_playwright

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        tmp_root = Path(td)
        with sync_playwright() as pw:
            browser = _launch_browser(pw)
            art_ctx = browser.new_context()
            art_page = art_ctx.new_page()
            proj_dir, cfg_path, slug = _build_demo_project(art_page, tmp_root)
            art_ctx.close()

            orig_p, orig_b = server.PROJECTS_DIR, server.BACKUP_DIR
            server.PROJECTS_DIR = tmp_root / "projects"
            server.BACKUP_DIR = tmp_root / "backup"
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), StudioRequestHandler)
            port = httpd.server_address[1]
            threading.Thread(target=httpd.serve_forever, daemon=True).start()

            ctx = browser.new_context(viewport={"width": 1440, "height": 900})
            page = ctx.new_page()
            page.add_init_script("localStorage.setItem('mvg_welcome_dont_ask_v1', '1');")
            try:
                page.goto(f"http://127.0.0.1:{port}/?project={slug}&dev=1", wait_until="domcontentloaded")
                page.wait_for_function("() => window.state?._projectLoadedSeq > 0 && (window.state?.projectData?.scenes?.length || 0) >= 4", timeout=15000)
                page.evaluate("() => { window.selectScene?.(0); window.seekTimeline?.(2.4, null, false); }")
                page.wait_for_timeout(450)

                # 1. Full Studio Overview (open Anchors or Scenes in split pane so workspace is showcased clearly)
                page.locator('.tab-btn[data-tab="anchors"]').click()
                page.wait_for_timeout(450)
                _shot(page, "overview_studio", None, [
                    {"num": 1, "selector": ".nav-tabs", "pos": "bottom", "ty": 1.0, "dy": 14},
                    {"num": 2, "selector": "#btnSaveProject", "pos": "bl", "dx": -6, "dy": 14},
                    {"num": 3, "selector": "#btnMainHelp", "pos": "bottom", "dy": 16, "amber": True},
                    {"num": 4, "selector": "#waveformCanvas", "pos": "tl", "tx": 0.90, "ty": 0.36, "dx": -18, "dy": -12, "outline": False},
                    {"num": 5, "selector": "#sceneInspector", "pos": "tr", "dx": -24, "dy": 18, "outline": False},
                    {"num": 6, "selector": "#workspaceSplitter", "pos": "center", "tx": 0.5, "ty": 0.45, "outline": False},
                    {"num": 7, "selector": "#sidePane", "pos": "tr", "dx": -48, "dy": 18, "outline": False},
                ])

                # 2. Timeline & Waveform Bar
                page.locator('.tab-btn[data-tab="timeline"]').click()
                page.evaluate("() => { window.selectScene?.(0); window.seekTimeline?.(5.2, null, false); }")
                page.wait_for_timeout(350)
                clip_tl = {"x": 0, "y": 48, "width": 1440, "height": 258}
                _shot(page, "tab_timeline", clip_tl, [
                    {"num": 1, "selector": "#btnPlayPause", "pos": "bottom", "dy": 16},
                    {"num": 2, "selector": "#btnCheckpointsModal", "pos": "bottom", "dy": 16},
                    {"num": 3, "selector": "#sceneJumpBar", "pos": "tr", "tx": 0.85, "ty": 0.5, "dx": -12, "dy": 0, "outline": False},
                    {"num": 4, "selector": "#waveformCanvas", "pos": "center", "tx": 0.415, "ty": 0.14, "dx": 18, "dy": 14, "outline": False},
                    {"num": 5, "selector": "#waveformCanvas", "pos": "center", "tx": 0.276, "ty": 0.62, "dx": 22, "dy": -14, "amber": True, "outline": False},
                    {"num": 6, "selector": "#waveformCanvas", "pos": "center", "tx": 0.66, "ty": 0.72, "dx": 0, "dy": 0, "outline": False},
                ])

                # 3. Scene Inspector (Render Settings tab + inspector sub-tabs bar)
                page.set_viewport_size({"width": 1160, "height": 980})
                page.evaluate("() => { window.selectScene?.(0); window.setInspectorSubtab?.('render', { persist: false }); document.getElementById('timelineBottom').scrollTop = 0; }")
                page.wait_for_timeout(300)
                clip_insp = _clip_of(page, "#timelineBottom", pad=4)
                _shot(page, "sub_inspector", clip_insp, [
                    {"num": 1, "selector": "#inspectorSceneId", "pos": "bottom", "tx": 0.85, "ty": 0.9, "dx": 16, "dy": 12},
                    {"num": 2, "selector": "#btnAnchorDropdownTrigger", "pos": "top", "ty": 0.0, "dy": -14},
                    {"num": 3, "selector": "#btnEndAnchorDropdownTrigger", "pos": "top", "ty": 0.0, "dy": -14},
                    {"num": 4, "selector": "#sceneVideoRenderer", "pos": "top", "ty": 0.0, "dy": -14},
                    {"num": 5, "selector": "#sceneFiltersRow", "pos": "top", "ty": 0.0, "dy": -14},
                    {"num": 6, "selector": "#inspectorTabsBar", "pos": "bottom", "tx": 0.55, "ty": 1.0, "dy": 14, "amber": True},
                ])

                # 4. Two-Pass Duet Repair & Takes Vault & Clip Import (Takes tab on S02)
                page.set_viewport_size({"width": 1160, "height": 1140})
                page.evaluate("""() => {
                  window.selectScene?.(1);
                  window.setInspectorSubtab?.('takes', { persist: false });
                  setTimeout(() => {
                    const tog = document.getElementById('btnToggleLipSyncRepair');
                    const bar = document.getElementById('lipSyncRepairBar');
                    if (bar && bar.style.display === 'none') tog?.click();
                    const tray = document.getElementById('sceneTakesTray');
                    if (tray) tray.scrollIntoView({ block: 'start' });
                  }, 150);
                }""")
                page.wait_for_timeout(500)
                clip_rep = page.evaluate("""() => {
                  const t = document.getElementById('sceneTakesTray')?.getBoundingClientRect();
                  const p = document.getElementById('sceneClipPreviewPane')?.getBoundingClientRect();
                  const lb = document.getElementById('timelineBottom')?.getBoundingClientRect();
                  if (!t || !p || !lb) return null;
                  const top = Math.max(lb.top, t.top - 8);
                  const bot = Math.min(window.innerHeight - 6, p.bottom + 8);
                  return { x: Math.max(0, lb.left), y: top, width: Math.min(window.innerWidth - lb.left, lb.width), height: Math.max(220, bot - top) };
                }""")
                _shot(page, "sub_duet_takes_repair", clip_rep, [
                    {"num": 1, "selector": "#sceneTakesList", "pos": "top", "tx": 0.5, "ty": 0.0, "dy": -14},
                    {"num": 2, "selector": "#btnUpscaleTake", "pos": "top", "dy": -14},
                    {"num": 3, "selector": "#lipSyncRepairBar", "pos": "tr", "dx": -42, "dy": -10, "amber": True},
                    {"num": 4, "selector": "#btnImportClipTake", "pos": "right", "dy": -14},
                    {"num": 5, "selector": "#clipVideoPlayer", "pos": "center", "tx": 0.56, "ty": 0.38, "dx": 22, "dy": -16, "outline": False},
                ])

                # 5. Scenes Tab (full width overview with 1 prompt & filters expanded on S02)
                page.set_viewport_size({"width": 1440, "height": 900})
                page.locator('.tab-btn[data-tab="scenes"]').click()
                page.wait_for_timeout(350)
                page.evaluate("""() => {
                  const b = document.querySelector('.scene-card[data-scene-idx="1"] .scene-prompt-preview-bar');
                  b?.click();
                }""")
                page.wait_for_timeout(250)
                clip_scn = _clip_of(page, "#tab-scenes", pad=2)
                _shot(page, "tab_scenes", clip_scn, [
                    {"num": 1, "selector": "#tab-scenes .scenes-toolbar-group:first-child", "pos": "bottom", "tx": 0.65, "dy": 16},
                    {"num": 2, "selector": "#tab-scenes .scenes-toolbar-group:last-child", "pos": "bottom", "tx": 0.55, "dy": 16},
                    {"num": 3, "selector": '.scene-card[data-scene-idx="0"] .scene-thumb-box', "pos": "right", "dx": 14, "dy": -8},
                    {"num": 4, "selector": '.scene-card[data-scene-idx="1"] .scene-settings-row', "pos": "top", "tx": 0.62, "dy": -14},
                    {"num": 5, "selector": '.scene-card[data-scene-idx="1"] .scene-prompt-drawer', "pos": "top", "tx": 0.85, "dy": -14, "amber": True},
                    {"num": 6, "selector": '.scene-card[data-scene-idx="0"] .scene-card-actions', "pos": "left", "dx": -14},
                ])

                # 6. Characters & Reference Library Tab (widened pane + tall viewport so entire detail + AI gen box shows cleanly)
                page.set_viewport_size({"width": 1540, "height": 1140})
                page.locator('.tab-btn[data-tab="characters"]').click()
                page.evaluate("() => { document.getElementById('sidePane').style.width = '920px'; }")
                page.wait_for_timeout(400)
                clip_chr = _clip_of(page, "#sidePane", pad=2)
                _shot(page, "tab_characters", clip_chr, [
                    {"num": 1, "selector": "#characterRosterList", "pos": "bottom", "dy": 14},
                    {"num": 2, "selector": "#editEntityTraits", "pos": "top", "tx": 0.82, "dy": -14},
                    {"num": 3, "selector": ".look-editor-card .input-look-tag", "pos": "top", "tx": 0.85, "dy": -14},
                    {"num": 4, "selector": ".char-ref-thumb-actions .btn-open-char-mask", "pos": "bottom", "dy": 14, "amber": True},
                    {"num": 5, "selector": ".char-gen-box", "pos": "tr", "dx": -16, "dy": -12},
                ])

                # 7. Mask & Character Extraction Studio Sub-Window
                page.locator("#characterDetailPane .btn-open-char-mask").first.click()
                page.locator("#charMaskModalOverlay").wait_for(state="visible", timeout=8000)
                page.wait_for_timeout(550)
                clip_mask = _clip_of(page, "#charMaskModalOverlay .char-mask-modal", pad=6)
                _shot(page, "sub_char_mask", clip_mask, [
                    {"num": 1, "selector": "#charMaskModalOverlay .char-mask-viewbar", "pos": "bottom", "tx": 0.45, "dy": 16},
                    {"num": 2, "selector": "#charMaskViewCanvas", "pos": "center", "tx": 0.25, "ty": 0.25, "outline": False},
                    {"num": 3, "selector": "#charMaskModalOverlay .char-mask-tool-grid", "pos": "left", "dx": -18},
                    {"num": 4, "selector": "#btnRunSam3Cut", "pos": "left", "dx": -18},
                    {"num": 5, "selector": "#btnRunAiIsolate", "pos": "left", "dx": -18},
                    {"num": 6, "selector": "#btnCharMaskSaveApply", "pos": "top", "dy": -16, "amber": True},
                ])
                page.locator("#btnCloseCharMaskModal").click()
                page.wait_for_timeout(200)

                # 8. Capture Ref Frame From Clip Sub-Window
                page.locator("#characterDetailPane .btn-crop-clip").first.click()
                page.locator("#cropClipModalOverlay").wait_for(state="visible", timeout=5000)
                page.wait_for_timeout(400)
                clip_crop = _clip_of(page, "#cropClipModalOverlay > div", pad=8)
                _shot(page, "sub_crop_clip", clip_crop, [
                    {"num": 1, "selector": "#cropModalClipSelect", "pos": "top", "tx": 0.85, "dy": -14},
                    {"num": 2, "selector": "#cropModalVideo", "pos": "center", "tx": 0.2, "ty": 0.25, "outline": False},
                    {"num": 3, "selector": "#btnCaptureCropFrame", "pos": "top", "dy": -16, "amber": True},
                ])
                page.locator("#btnCloseCropModal").click()
                page.wait_for_timeout(200)

                # 9. Scene Anchors Tab (tall viewport + wide pane so whole A01 card + takes strip + generate fit completely)
                page.set_viewport_size({"width": 1760, "height": 1480})
                page.locator('.tab-btn[data-tab="anchors"]').click()
                page.evaluate("() => { document.getElementById('sidePane').style.maxWidth = 'none'; document.getElementById('sidePane').style.width = '1120px'; }")
                page.wait_for_timeout(450)
                clip_anc = _clip_of(page, "#sidePane", pad=2)
                _shot(page, "tab_anchors", clip_anc, [
                    {"num": 1, "selector": "#tab-anchors #btnGenMissingAnchors", "pos": "bottom", "dy": 14},
                    {"num": 2, "selector": '.anchor-card[data-aid="A01"] .anchor-thumb', "pos": "tl", "dx": 18, "dy": 18, "outline": False},
                    {"num": 3, "selector": '.anchor-card[data-aid="A01"] .anchor-card-mini-btns', "pos": "top", "dy": -14, "amber": True},
                    {"num": 4, "selector": '.anchor-card[data-aid="A01"] .anchor-card-settings-grid', "pos": "top", "tx": 0.88, "dy": -12},
                    {"num": 5, "selector": '.anchor-card[data-aid="A01"] .anchor-card-prompt', "pos": "right", "tx": 1.0, "ty": 0.5, "dx": -14},
                    {"num": 6, "selector": '.anchor-card[data-aid="A01"] .anchor-source-refs-panel', "pos": "top", "tx": 0.88, "dy": -12},
                    {"num": 7, "selector": '.anchor-card[data-aid="A01"] .anchor-takes-box', "pos": "top", "tx": 0.72, "dy": -12},
                    {"num": 8, "selector": '.anchor-card[data-aid="A01"] [data-action="generate-anchor"]', "pos": "top", "dy": -14, "amber": True},
                ])

                # 10. Anchor Takes Gallery Sub-Window (specifically requested!)
                page.locator('.anchor-card[data-aid="A01"] [data-aact="gallery"]').click()
                page.locator("#anchorTakesGalleryModal").wait_for(state="visible", timeout=5000)
                page.wait_for_timeout(450)
                clip_gal = _clip_of(page, "#anchorTakesGalleryModal .anchor-gallery-modal", pad=6)
                _shot(page, "sub_anchor_gallery", clip_gal, [
                    {"num": 1, "selector": "#galleryAnchorSwitcher", "pos": "bottom", "dy": 14},
                    {"num": 2, "selector": "#btnGalleryNewBlankAnchor", "pos": "bottom", "dy": 14},
                    {"num": 3, "selector": "#btnGalleryGenerateTakes", "pos": "bottom", "dx": -14, "dy": 14, "amber": True},
                    {"num": 4, "selector": "#gallerySourceRefsBar .anchor-source-refs-panel", "pos": "top", "tx": 0.85, "dy": -12},
                    {"num": 5, "selector": "#anchorTakesGalleryGrid .anchor-gallery-card:first-child .anchor-gallery-imgwrap", "pos": "center", "tx": 0.28, "ty": 0.52, "outline": False},
                    {"num": 6, "selector": "#anchorTakesGalleryGrid .anchor-gallery-card:first-child .take-sources-row", "pos": "right", "tx": 1.0, "dx": 14},
                    {"num": 7, "selector": "#anchorTakesGalleryGrid .anchor-gallery-card:nth-child(2) [data-gtact='use']", "pos": "top", "dy": -14},
                ])

                # 11. Take Lightbox Sub-Window (opened from inside Gallery)
                page.locator("#anchorTakesGalleryGrid .anchor-gallery-card:first-child .anchor-gallery-imgwrap img").click()
                page.locator("#anchorTakeLightboxModal").wait_for(state="visible", timeout=5000)
                page.wait_for_timeout(350)
                clip_lb = {"x": 0, "y": 0, "width": 1540, "height": 1160}
                _shot(page, "sub_take_lightbox", clip_lb, [
                    {"num": 1, "selector": "#lightboxTakeTitle", "pos": "bottom", "ty": 1.0, "dy": 16},
                    {"num": 2, "selector": "#btnLightboxNativeFs", "pos": "bottom", "ty": 1.0, "dy": 16, "amber": True},
                    {"num": 3, "selector": "#btnLightboxNext", "pos": "left", "tx": 0.0, "dx": -18},
                    {"num": 4, "selector": "#anchorTakeLightboxModal .take-lightbox-strip", "pos": "top", "ty": 0.0, "dy": -18},
                ])
                page.locator("#btnLightboxClose").click()
                page.wait_for_timeout(150)
                page.locator("#btnCloseAnchorGallery").click()
                page.wait_for_timeout(200)

                # 12 & 13. Project & Models Settings Tab (Top General/Res/Master + Bottom Models/Filters/Cloud/Neg all unclipped)
                page.set_viewport_size({"width": 1680, "height": 1340})
                page.evaluate("() => { document.getElementById('sidePane').style.maxWidth = 'none'; document.getElementById('sidePane').style.width = '980px'; }")
                page.locator('.tab-btn[data-tab="settings"]').click()
                page.evaluate("() => { const sb = document.querySelector('#sidePane .side-pane-body'); if (sb) sb.scrollTop = 0; }")
                page.wait_for_timeout(350)
                clip_set = _clip_of(page, "#sidePane", pad=2)
                _shot(page, "tab_settings_general", clip_set, [
                    {"num": 1, "selector": "#cfgMasterAudio", "pos": "top", "dy": -12},
                    {"num": 2, "selector": "#cfgRenderOverlap", "pos": "top", "dy": -12},
                    {"num": 3, "selector": "#resolutionCardsContainer", "pos": "top", "tx": 0.88, "dy": -12, "amber": True},
                    {"num": 4, "selector": "#cfgMasterResolution", "pos": "top", "dy": -12},
                ])
                page.evaluate("() => { document.getElementById('cfgDefaultAnchorRenderer')?.closest('.form-grid')?.previousElementSibling?.scrollIntoView({ block: 'start' }); }")
                page.wait_for_timeout(350)
                _shot(page, "tab_settings_models_cloud", clip_set, [
                    {"num": 1, "selector": "#cfgDefaultAnchorRenderer", "pos": "top", "dy": -12},
                    {"num": 2, "selector": "#cfgDefaultSpatialUpsampling", "pos": "top", "dy": -12},
                    {"num": 3, "selector": "#cfgFilterAiRefiner", "pos": "top", "dy": -12},
                    {"num": 4, "selector": "#cfgNegativePrompt", "pos": "top", "tx": 0.85, "dy": -12},
                    {"num": 5, "selector": "#falSettingsSection", "pos": "tr", "dx": -42, "dy": -10, "amber": True},
                ])

                # 14. Render Queue & Live Logs Tab (1340px wide so ALL columns Status/Reason/Actions show cleanly)
                page.set_viewport_size({"width": 1860, "height": 940})
                page.evaluate("() => { document.getElementById('sidePane').style.maxWidth = 'none'; document.getElementById('sidePane').style.width = '1340px'; }")
                page.locator('.tab-btn[data-tab="console"]').click()
                page.wait_for_timeout(450)
                clip_con = _clip_of(page, "#sidePane", pad=2)
                _shot(page, "tab_console", clip_con, [
                    {"num": 1, "selector": "#btnRenderAll", "pos": "bottom", "dy": 14},
                    {"num": 2, "selector": "#consoleEngineToggles", "pos": "bottom", "tx": 0.62, "dy": 14, "amber": True},
                    {"num": 3, "selector": "#btnConsoleLogs", "pos": "bottom", "dy": 14},
                    {"num": 4, "selector": "#activeTaskCard", "pos": "tr", "dx": -18, "dy": 16},
                    {"num": 5, "selector": "#btnQueueAll", "pos": "top", "dy": -14},
                    {"num": 6, "selector": "#queueTableBody tr:first-child", "pos": "bottom", "tx": 0.55, "dy": 16},
                ])

                # 15. Master Video Tab (880px wide so controls fit cleanly on single row + Guides overlay crisp)
                page.evaluate("() => { document.getElementById('sidePane').style.width = '880px'; }")
                page.locator('.tab-btn[data-tab="master"]').click()
                page.evaluate("() => { window.toggleSceneMasterLoop?.(1); }")
                page.wait_for_timeout(450)
                clip_mst = _clip_of(page, "#sidePane", pad=2)
                _shot(page, "tab_master", clip_mst, [
                    {"num": 1, "selector": "#masterLoopBadge", "pos": "bottom", "dy": 14},
                    {"num": 2, "selector": "#masterTabResSelect", "pos": "bottom", "dy": 14},
                    {"num": 3, "selector": "#btnToggleMasterRoiOverlay", "pos": "bottom", "dy": 14, "amber": True},
                    {"num": 4, "selector": "#btnStitchMasterFromTab", "pos": "bottom", "dy": 14},
                    {"num": 5, "selector": "#masterVideoPlayer", "pos": "center", "tx": 0.48, "ty": 0.48, "outline": False},
                ])

                # 16. Checkpoints & Rollback Vault Modal
                page.locator("#btnCheckpointsModal").click()
                page.locator("#checkpointsModal").wait_for(state="visible", timeout=5000)
                page.wait_for_timeout(350)
                clip_ck = _clip_of(page, "#checkpointsModal > div", pad=8)
                _shot(page, "sub_checkpoints", clip_ck, [
                    {"num": 1, "selector": "#vaultStatsDisplay", "pos": "bottom", "dy": 14},
                    {"num": 2, "selector": "#btnCreateCheckpoint", "pos": "left", "dx": -18, "amber": True},
                    {"num": 3, "selector": "#checkpointsList > div:first-child", "pos": "top", "tx": 0.72, "dy": -12},
                ])
                page.locator("#btnCloseCheckpointsModal").click()
                page.wait_for_timeout(150)

                # 17. Timeline Marker Modal
                page.evaluate("() => { window.openMarkerModal?.(1); }")
                page.locator("#markerModal").wait_for(state="visible", timeout=5000)
                page.wait_for_timeout(250)
                clip_mk = _clip_of(page, "#markerModal > div", pad=8)
                _shot(page, "sub_marker_modal", clip_mk, [
                    {"num": 1, "selector": "#markerNameInput", "pos": "top", "tx": 0.88, "dy": -12},
                    {"num": 2, "selector": "#btnMarkerNudgeUp", "pos": "top", "dy": -12},
                    {"num": 3, "selector": "#btnJumpToMarker", "pos": "top", "dy": -14, "amber": True},
                ])
                page.locator("#btnMarkerModalClose").click()
                page.wait_for_timeout(150)

                # 18. Split Scene Modal
                page.locator('.tab-btn[data-tab="timeline"]').click()
                page.evaluate("() => { window.selectScene?.(1); window.splitScene?.(1, 8.4); }")
                page.locator("#splitSceneModal").wait_for(state="visible", timeout=5000)
                page.wait_for_timeout(250)
                clip_sp = _clip_of(page, "#splitSceneModal > div", pad=8)
                _shot(page, "sub_split_scene", clip_sp, [
                    {"num": 1, "selector": "#splitTimeInput", "pos": "top", "tx": 0.75, "dy": -12},
                    {"num": 2, "selector": "#btnSplitUsePlayhead", "pos": "bottom", "dy": 14, "amber": True},
                    {"num": 3, "selector": "#splitPreviewText", "pos": "top", "tx": 0.85, "dy": -12},
                ])
                page.locator("#btnSplitModalClose").click()

                print(f"Generated {len(list(OUT_DIR.glob('*.png')))} annotated help PNGs in {OUT_DIR}")
            finally:
                try:
                    ctx.close()
                except Exception:
                    pass
                try:
                    httpd.shutdown()
                    httpd.server_close()
                except Exception:
                    pass
                try:
                    browser.close()
                except Exception:
                    pass
                server.PROJECTS_DIR = orig_p
                server.BACKUP_DIR = orig_b
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
