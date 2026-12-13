---
name: mvg-compositing-and-transitions
description: Anchor/portal image compositing, window/mirror/screen fly-through transitions, FL2VA 2-chunk anchor_end handoffs, dynamic CRT screen inserts, and visual mask QA.
---

# MVG Compositing & Seamless Portal Transitions

Use this skill whenever building portal transitions (flying into/out of windows, CRT monitors, mirrors, doorways, or picture frames), cleaning up anchor borders/logos, or preparing composited mid-anchors for seamless scene-to-scene handoffs.

---

## 1. Choosing the Right Transition Architecture

Pick the simplest pattern that matches whether the inserted visual is **static** or **volatile**:

| Pattern | When to Use | How It Works |
| :--- | :--- | :--- |
| **1. Static Composited Mid-Anchor + 2-Chunk FL2VA** *(Default)* | The destination scene starts on a fixed anchor image (or a known frame of a locked clip), e.g., flying through a tower window (`S17 -> A16b -> S18`). | Composite the target scene's opening frame into a mid-transition exterior/portal plate (`A16b`) using `composite_portal.py`. Render the approach scene in **2 chunks on FL2VA** (`#1`/`#2`): `c01` lands on `anchor_end = A16b`, `c02` pushes through the portal to `anchor_end = next_scene_start`. |
| **2. Dynamic Runtime Pipeline Composite (`crt_screen.py`)** | The inserted visual comes from an **upstream scene's live rendered video** (`continue_from: "prev"`) that changes whenever the upstream scene is re-rendered (e.g., `S35 -> S36` CRT monitor pullback). | Enable `filters.selective_color_crt.screen_from_start: true` on the scene/chunks so `work/pipeline/crt_screen.py` automatically extracts frame 0 from the upstream render, composites it into `anchor_end` before rendering, and invalidates hashes cleanly whenever the upstream clip changes. |
| **3. Hybrid 2.5D VFX Push-Through** *(Fallback)* | A diffusion pass (`c02`) noticeably morphs intricate subjects inside the portal during the final ~1–1.5s cross-through. | Keep FL2VA for `c01` arriving at the composited portal (`A16b`), then perform the final pass-through deterministically with OpenCV/FFmpeg (scaling/easing the foreground window frame off-screen with radial/motion blur while the true destination frame scales to 100%). |

---

## 2. Critical Pipeline Rules (Prevent Common Failures)

1. **Ref2VA (`#9`/`#10`) Ignores `anchor_end` (`<Picture 2>`)**:
   - MiniMax H3 Ref2VA models have `supports_image_refs: true` and default `supports_end_anchor: false`.
   - Any scene or transition relying on `anchor_end` to hit a portal plate or next-scene start frame **must explicitly set an FL2VA renderer** (e.g., `"renderer": 1` or `"renderer": 2` in `model_profiles.json`).
   - Remember: when switching a scene to FL2VA, `@character` tags expand to prose automatically (no `<Picture 2..>` ref conflicts).
2. **Match Stitched Start Frame When Shifting Scene Boundaries**:
   - Stage 3 (`work/pipeline/stage3_master.py`) trims clips by `head_offset_s = max(0, scene.start - render_start)`.
   - If you move `S_next.start` later while keeping `S_next`'s existing locked render, Stage 3 will start `S_next` at `t = head_offset_s` inside its MP4 — **not** at `t = 0`.
   - Verify the exact frame at `t = head_offset_s` (or pass `--source <S_next.mp4> --source-time <head_offset_s>` to `composite_portal.py`) so the portal composite and `anchor_end` match the *actual* stitched cut frame pixel-for-pixel.
3. **Mandatory Visual Mask & Seam QA Before GPU Rendering**:
   - Always pass `--preview <qa_strip.jpg>` to `composite_portal.py` and visually inspect the 3-panel QA sheet (`1. MASK & QUAD`, `2. FULL COMPOSITE`, `3. PORTAL SEAM CROP`) with `read_file` **before** queuing any video render.
   - Check all 4 corners for alignment drift, dark-mullion bleed, black-level mismatch, or unnaturally sharp/clean edges compared to the exterior plate's grain.
4. **Preserve Originals**:
   - Always keep uncomposited exterior plates in `projects/<slug>/work/anchor_sources/` and pass `--backup-dir projects/<slug>/backup` when overwriting an existing anchor image.

---

## 3. CLI Tool: `composite_portal.py`

Run using the Wan2GP/Pinokio Python environment (which ships OpenCV + NumPy; check `PINOKIO_PY` in `config.local.bat`):

```bash
# Flat perspective window/doorway/mirror composite with auto-detected bright pane,
# dark mullion preservation, glass reflection overlay, monochrome lock, and 3-panel QA preview:
D:\pinokio\api\wan.git\app\venv\Scripts\python.exe \
  .agents/skills/mvg-compositing-and-transitions/scripts/composite_portal.py \
  --plate projects/<slug>/work/anchor_sources/A16b_Base.png \
  --source projects/<slug>/work/anchors/A17b_Target.jpg \
  --output projects/<slug>/work/anchors/A16b_Window_Approach.jpg \
  --auto-aperture bright --fit cover \
  --keep-dark-mullions 60 --glass-reflect 0.16 --vignette 0.28 \
  --monochrome --grain 0.015 --resize 1920x1088 \
  --preview <scratch>/a16b_qa.jpg \
  --backup-dir projects/<slug>/backup

# Explicit 4-corner quad (TL;TR;BR;BL in pixels or 0..1 normalized coords) from a video frame:
D:\pinokio\api\wan.git\app\venv\Scripts\python.exe \
  .agents/skills/mvg-compositing-and-transitions/scripts/composite_portal.py \
  --plate plate.png --source projects/<slug>/work/renders/S18_silent_1920x1088.mp4 --source-time 2.0 \
  --corners "0.18,0.19;0.82,0.19;0.82,0.81;0.18,0.81" \
  --output out.jpg --preview qa.jpg

# Curved CRT bezel mode (delegates to work/pipeline/crt_screen.py):
D:\pinokio\api\wan.git\app\venv\Scripts\python.exe \
  .agents/skills/mvg-compositing-and-transitions/scripts/composite_portal.py \
  --curved --plate crt_template.jpg --source screen_img.jpg --output crt_out.jpg --scanlines 0.14
```

### Key Flags for Realism
- `--corners` / `--auto-aperture bright|dark` (+ `--roi x0,y0,x1,y1`, `--thresh`, `--use-contour-mask`): defines the portal aperture; always prefer explicit `--corners` if auto-detection drifts on uneven reflections.
- `--keep-dark-mullions <thresh>`: keeps foreground iron/wood bars darker than `<thresh>` in front of the inserted scene.
- `--inset <px>` + `--feather <px>`: prevents bright exterior glass rim halos along the frame edge.
- `--glass-reflect <0..1>`: screen-blends specular highlights and rain streaks from the original window pane *over* the interior image.
- `--vignette <0..1>`: adds recessed inner frame shadow so the interior sits naturally *behind* the aperture.
- `--fit cover|hybrid|stretch|contain`, `--zoom`, `--shift-x`, `--shift-y`: frames the interior hero subject cleanly inside the window without cutting off faces or key apparatus.
- `--monochrome`, `--gain`, `--gamma`, `--black-lift`, `--grain`: matches silver-gelatin contrast, exposure, and 35mm texture.

---

## 4. Two-Chunk Portal Fly-Through Prompting Pattern (FL2VA)

When configuring the approach scene (e.g., `S17` -> `S18`):
- **Chunk 1 (`c01`, ~50% duration)**: `anchor` = wide establishing shot, `anchor_end` = composited portal close-up (`A16b`). Prompt an immediate, unbroken forward aerial dolly straight to the window on frame 1 so the camera glides cleanly up to the glass revealing the exact interior scene of `<Picture 2>`.
- **Chunk 2 (`c02`, ~50% duration)**: continues seamlessly from `c01` (`overlap_frames: 18`, `color_match: true`, `texture_clamp: true`), `anchor_end` = destination opening frame (`A17b`). Prompt a brief, legible push directly *through* the rain-streaked glass pane so the dark window casing sweeps smoothly outward past all four edges of the lens, landing rock-steady on the exact framing of `<Picture 2>` with zero hard cut and zero interior morphing.
- **Scale cues & >50× skyscraper zooms (3-Chunk Pattern):** On exterior window close-ups (`A16b`), **never leave sky or outer building rooflines visible at the edges** — frame the target window edge-to-edge with continuous masonry and cropped neighboring windows so FL2VA preserves true human room scale instead of opening up the whole building. When zooming from a wide skyline where one window is only ~5 px wide, insert a **mid-facade bridge anchor (`A16a`, e.g., 3 chunks: skyline -> facade grid -> single window -> interior)** for smooth camera velocity and rock-solid scale continuity.
- Keep `S_next` unchanged if its existing `render_start..render_end` still covers the shifted `start..end`, and avoid setting `continue_from: "prev"` on a locked `S_next` unless you actually intend to re-render `S_next`.
