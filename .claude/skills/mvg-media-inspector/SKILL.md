---
name: mvg-media-inspector
description: Inspects generated video clips, anchor/reference images, audio files, filmstrips, and ffprobe stream metadata without heavy token overhead.
---

# MVG Media Inspector

Use this skill whenever you need to inspect rendered MP4 clips, anchor/character images, audio stems, or filmstrips in the Music Video Generation Studio.

---

## 1. Automated Low-Token Critique (`critique_scene.py`) — ALWAYS RUN THIS FIRST

Instead of loading dozens of high-res frames into your context window, run **Tier 0** (CPU metrics, 1–4s/scene) first, and optionally **Tier 1** (`--vlm`, local Qwen3-VL yes/no checklist QA when GPU is idle):

```bash
# 1. Inspect cached/fresh Tier 0 CPU report for specific scenes (fast, works anytime)
python .agents/skills/mvg-media-inspector/scripts/critique_scene.py <project_slug> S09 S19

# 2. Scan an entire project, printing only scenes/anchors with issues
python .agents/skills/mvg-media-inspector/scripts/critique_scene.py <project_slug> --all --anchors --issues-only

# 3. Run Tier 1 local Qwen3-VL visual checklist QA (only when GPU is idle — auto-selects 4B on 8 GB GPUs / 8B on >=13.5 GB GPUs)
python .agents/skills/mvg-media-inspector/scripts/critique_scene.py <project_slug> S09 --anchors --vlm
```

**Review protocol (minimize vision tokens):**
1. Read the compact text output first (`motion_freeze`, `hard_cut`, `rapid_transform`, `chunk_drift`, `lipsync_offset`, `lipsync_drift`, `color_leak`, `grain`, plus any `vlm:FAIL` checks).
2. Open **ONLY** the flag-only contact sheet (`projects/<slug>/work/critique/<SID>_flags.jpg`) — or extract 1–2 frames at exact `@t0s` timestamps — when Tier 0 / Tier 1 actually flags a scene. Never bulk-open clean scenes.
3. Also add explicit `critique_checks` (`[{"q": "...", "expect": "yes"|"no"}]`) to tricky scenes, anchors, or characters so Tier 1 catches semantic defects automatically.

---

## 2. Fast CLI Commands (`inspect_clip.py`)

### 2.1 Inspect Video, Image, or Audio File
Outputs resolution, exact duration, frame count, FPS, codec, pixel format, and audio sample rate/channels:
```bash
python .agents/skills/mvg-media-inspector/scripts/inspect_clip.py projects/all_or_nothing/work/renders/S01_male_solo_1344x768.mp4
python .agents/skills/mvg-media-inspector/scripts/inspect_clip.py projects/all_or_nothing/work/anchors/A01.jpg --json
```

### 2.2 Generate Evenly-Spaced 5-Frame Review Filmstrip
Spaced proportionally across the full duration of the clip (works for any length clip):
```bash
python .agents/skills/mvg-media-inspector/scripts/inspect_clip.py <path_to_mp4> --strip
python .agents/skills/mvg-media-inspector/scripts/inspect_clip.py <path_to_mp4> --strip --output-dir <dir>
```

### 2.3 Batch-Scan a Project's Audio Folder (Useful for New Projects)
Lists every audio track/stem in `projects/<slug>/audio/` with duration, sample rate, channels, and codec:
```bash
python .agents/skills/mvg-media-inspector/scripts/inspect_clip.py projects/<slug>/audio --scan-audio
python .agents/skills/mvg-media-inspector/scripts/inspect_clip.py projects/<slug>/audio --scan-audio --json
```

### 2.4 Embedded Wan2GP Generation Metadata
Wan2GP embeds exact render settings JSON in each rendered MP4's `format_tags.comment` (extractable via `read_embedded_render_settings` in `work/pipeline/media_utils.py` or `ffprobe -show_entries format_tags=comment`). Use this to verify the exact `model_type`, `video_prompt_type`, `masking_strength`, and `denoising_strength` of any take before troubleshooting visual artifacts.
