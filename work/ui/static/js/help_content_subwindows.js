/**
 * Help Topic Content — Sub-Windows, Modals & Inline Studio Panels
 */
(function () {
  "use strict";

  const SUBWINDOW_TOPICS = {
    "sub-anchor-gallery": {
      group: "Sub-Windows & Tools",
      icon: "🖼️",
      title: "Anchor Takes Gallery",
      summary:
        "Sub-window for iterating on any Stage 1 Anchor — edit prompts, bind per-anchor source references, roll 1–99 seed takes side by side, activate favorites, or promote spare takes into new Anchors.",
      workflowRole: "<b>Workflow Role (Step 3):</b> Click an anchor's 🖼️ Gallery / Open Gallery button to test multiple variations cleanly without losing prior renders.",
      figure: {
        src: "help_img/sub_anchor_gallery.png",
        caption: "Anchor Takes Gallery — Anchor Switcher, Batch Tools, Source References & Multi-Take Grid",
        legend: [
          { num: 1, label: "Anchor Switcher & Count", desc: "Jump directly between A01, A02, etc. inside the modal without returning to the main tab grid." },
          { num: 2, label: "Batch & Anchor Actions", desc: "☑ Select All, 🗑 Delete Selected (with Shift+click card range select), + New Blank Anchor, and 🗑 Delete Anchor." },
          { num: 3, label: "Prompt, Seed & Batch Takes (1–99)", desc: "Edit prompt (@tags supported), randomize 🎲 seed, choose how many new takes to roll, and click ⚡ Generate Takes." },
          { num: 4, label: "Per-Anchor Source Refs Bar", desc: "Switch Auto / Custom / Text-Only, attach 📁 + Source or 📎 Pick Existing images, and click <imageN> tags to insert into prompt." },
          { num: 5, label: "Take Card & Range Checkbox", desc: "Tick checkboxes (Shift+click for ranges) for cleanup; green border & badge marks ACTIVE ANCHOR. Click image to open Lightbox." },
          { num: 6, label: "Seed, Res, Model & Provenance", desc: "Logs exact Seed, Resolution, Model, prompt, and attached Source Images used for each specific take." },
          { num: 7, label: "Activate, Promote or Delete", desc: "Customize suffix + click + New Anchor to split a great alternate into its own slot, click ✓ Use for [AID] to make active, or 🗑 Delete." }
        ]
      },
      cards: [
        {
          title: "Step-by-Step Multi-Take Iteration Workflow",
          bullets: [
            "<b>1. Set Cast/Lighting Sources:</b> Ensure expected `<image1>`/`<image2>` chips appear in the Source Bar (switch to `Custom` to override `@character`/shared defaults or click `×` to exclude one photo).",
            "<b>2. Roll Variations:</b> Set <b>Takes</b> to `3–6` and click <b>⚡ Generate Takes</b>; Studio automatically picks unused seeds sequentially so you never repeat a render.",
            "<b>3. Inspect &amp; Decide:</b> Click any thumbnail to flip 1:1 in the <b>Lightbox</b> (`←`/`→`). Click <b>✓ Use for [AID]</b> on your favorite, or type a label (e.g. `Elena_Close_B`) and click <b>+ New Anchor</b> to turn a runner-up into a separate cut anchor!",
            "<b>4. Clean Up Fast:</b> Tick the first unwanted card checkbox, hold `Shift` and tick the last unwanted card, then click <b>🗑 Delete Selected</b>."
          ]
        }
      ]
    },

    "sub-char-mask": {
      group: "Sub-Windows & Tools",
      icon: "✂️",
      title: "Mask & Character Extraction Studio",
      summary:
        "Interactive AI segmentation, manual edge-feather painting, and clean-plate de-occlusion window for turning messy stage photos into crisp white-backdrop cutouts.",
      workflowRole: "<b>Workflow Role (Step 2):</b> Clean isolated cutouts prevent background clutter from bleeding into multi-reference models (`#19 LTX-2.5 MSR` and `#20 Ingredients`).",
      figure: {
        src: "help_img/sub_char_mask.png",
        caption: "Mask & Extraction Studio — View Switcher, Manual Brush/SAM3 Tools, AI Engines & Clean-Plate De-Occlude",
        legend: [
          { num: 1, label: "Canvas View Modes", desc: "Switch 🎨 Red Mask Tint, ⬜ White MSR View, 🏁 Checkerboard RGBA, ↔️ Split Wipe slider, and 🔮 U²-Net MSR Preview." },
          { num: 2, label: "Interactive Mask Canvas", desc: "Paint directly with adjustable brush/feather, drag a Subject Box, or click positive/negative SAM3 point pins." },
          { num: 3, label: "Manual Brush, Points & Edge Polish", desc: "Paint Keep (+), Erase Cut (-), Subject Box, SAM3 +Keep / -Drop, Brush & Feather sliders, Undo/Redo/Invert/Reset, & PyMatting." },
          { num: 4, label: "AI Segmentation Engines", desc: "⚡ YOLOv8m-seg Auto-Split picks multi-person pills, ✂️ SAM 3.1 precision cutout (supports text prompt!), ✨ BiRefNet hair cutout, & 🔮 U²-Net preview." },
          { num: 5, label: "AI Clean-Plate De-Occlusion", desc: "Queues an image-edit pass to regenerate occluded torso/arms behind foreground mic stands or crowds as a brand-new Take." },
          { num: 6, label: "Export & Apply Actions", desc: "➕ Save & Keep Both preserves raw + cutout separately; 💾 Save Cutout & Apply writes white-backdrop RGB + alpha & sets cutout active." }
        ]
      },
      cards: [
        {
          title: "Recommended Extraction Workflow",
          bullets: [
            "<b>Group Photos (`YOLO`):</b> Click <b>⚡ Auto-Split People</b> to isolate individual performers into clickable detection pills.",
            "<b>Clean Single Cutouts (`SAM 3.1` / `BiRefNet`):</b> Optionally enter a short cue (e.g. `singer in blue jacket`), click <b>✂️ SAM 3.1</b> or <b>✨ BiRefNet</b>, then polish hair or microphone edges with <b>Paint Keep (+)</b> / <b>Erase Cut (-)</b>.",
            "<b>Verify Before Saving:</b> Switch View to <b>⬜ White MSR View</b> or <b>🔮 U²-Net Preview</b> (requires White Background so `#19 MSR` never blackens fringes), keep <b>PyMatting</b> checked, and click <b>💾 Save Cutout &amp; Apply</b>."
          ]
        }
      ]
    },

    "sub-take-lightbox": {
      group: "Sub-Windows & Tools",
      icon: "🔍",
      title: "Fullscreen Take Lightbox",
      summary:
        "Distraction-free high-resolution take comparison viewer for inspecting subtle differences in eyes, hands, lighting, and prompt/source metadata across Anchor or Character Look takes.",
      workflowRole: "<b>Workflow Role (Steps 2 &amp; 3):</b> Click any thumbnail in an Anchor card, Anchor Takes Gallery, or Character Look strip to inspect full details.",
      figure: {
        src: "help_img/sub_take_lightbox.png",
        caption: "Fullscreen Take Lightbox — Topbar Metadata, Quick Actions, Full Stage & Strip Switcher",
        legend: [
          { num: 1, label: "Take Identity & Telemetry", desc: "Shows Take # of N, ✓ ACTIVE badge, exact Seed, Resolution, Engine Model, and keyboard arrow hints." },
          { num: 2, label: "One-Click Decisions & Fullscreen", desc: "Activate ✓ Use for [AID], promote via + New Anchor, delete, toggle ⛶ Native Fullscreen, or ↗ open raw file in a new tab." },
          { num: 3, label: "High-Res Stage & Navigation", desc: "Click ‹ / › arrows (or press ← / → on keyboard) to flip instantly while keeping your eye locked on facial details." },
          { num: 4, label: "Prompt, Sources & Take Strip", desc: "Audits exact prompt text and source reference chips used for the take, plus clickable bottom thumbnail strip." }
        ]
      },
      cards: [
        {
          title: "A/B Face & Finger Comparison Tip",
          bullets: [
            "Hit <b>⛶ Fullscreen</b> and step rapidly with <b><code>←</code> / <code>→</code></b> arrow keys: stationary subjects snap cleanly into the same screen pixels, making eye alignment and hand anomalies jump out immediately. Press <b><code>Esc</code></b> to exit."
          ]
        }
      ]
    },

    "sub-crop-clip": {
      group: "Sub-Windows & Tools",
      icon: "📸",
      title: "Capture Reference Frame from Clip",
      summary:
        "Extracts a crisp, uncompressed still frame from any rendered scene MP4 and appends it directly to the active Character Look's reference library.",
      workflowRole: "<b>Workflow Role (Steps 2 &amp; 6):</b> Once an opening scene nails a character's lighting or face, capture a frame from that MP4 so later scenes lock onto the rendered likeness.",
      figure: {
        src: "help_img/sub_crop_clip.png",
        caption: "Capture Reference Modal — Rendered Clip Selector, Video Scrubber & Timestamp Capture",
        legend: [
          { num: 1, label: "Rendered Clip Selector", desc: "Pick any rendered MP4 clip (Solo, Pass 1, or Pass 2) currently on disk for this project." },
          { num: 2, label: "Frame Scrubber Player", desc: "Play, pause, or scrub frame-by-frame to find sharp lighting without motion blur or blinking eyes." },
          { num: 3, label: "Capture Frame Button", desc: "Grabs the exact frame timestamp shown at bottom left and attaches it to your Character Look gallery." }
        ]
      },
      cards: [
        {
          title: "Continuity Workflow Tip",
          bullets: [
            "After capturing, if the frame includes unwanted background stage lights, click <b>✂️ Mask</b> on the new thumbnail in Characters &amp; Refs to isolate a clean white cutout before using it in `#19 MSR` or `#20 Ingredients`."
          ]
        }
      ]
    },

    "sub-checkpoints": {
      group: "Sub-Windows & Tools",
      icon: "🏛️",
      title: "Project Checkpoints & Rollback Vault",
      summary:
        "Instant zero-GPU snapshot vault archiving your project JSON timeline, settings, hashes, and active Take pointers — never deleting rendered media in `takes/`.",
      workflowRole: "<b>Safety Net Across Steps 4–7:</b> Studio captures `AUTO PRE-RENDER` checkpoints before batches; create `MANUAL` checkpoints before bold re-edits.",
      figure: {
        src: "help_img/sub_checkpoints.png",
        caption: "Checkpoints & Rollback Vault — Vault Disk Stats, Create Milestone & Zero-GPU Rollback",
        legend: [
          { num: 1, label: "Vault Disk Telemetry", desc: "Live count of vaulted scenes, archived MP4 takes, and total disk usage in MB." },
          { num: 2, label: "+ Create Checkpoint", desc: "Save a named manual snapshot of current cuts, prompts, settings, and active take choices in <1 second." },
          { num: 3, label: "Snapshot Cards & ↺ Rollback", desc: "Distinguishes AUTO PRE-RENDER from MANUAL checkpoints. Rollback auto-saves a pre_rollback safety checkpoint first!" }
        ]
      },
      cards: [
        {
          title: "What Rollback Restores (Non-Destructively)",
          bullets: [
            "<b>Restored cleanly:</b> Scene timings, prompts, settings, models, markers, `state_hashes`, and every scene's active video take pointer on disk.",
            "<b>Never deleted:</b> Newer renders remain safely in the <b>🎬 Scene Takes Vault</b> so you can cherry-pick an individual clip forward even after rolling back!"
          ]
        }
      ]
    },

    "sub-marker-modal": {
      group: "Sub-Windows & Tools",
      icon: "🚩",
      title: "Timeline Marker Editor",
      summary:
        "Creates, renames, color-codes, and micro-nudges named timeline cue flags synced directly to song beats and scene prompt cue tags.",
      workflowRole: "<b>Workflow Role (Step 4):</b> Anchor visual actions (`<chorus drop>`) to exact beats so prompts dynamically adjust if scene start times change.",
      figure: {
        src: "help_img/sub_marker_modal.png",
        caption: "Timeline Marker Editor — Cue Name, Timestamp Precision Nudge & Color Palette",
        legend: [
          { num: 1, label: "Marker Label / Cue Name", desc: "Type a readable name; Studio inserts it into prompts as <name> (relative seconds) or <name:frame> (exact frame)." },
          { num: 2, label: "Timestamp & ±0.1s Nudge", desc: "Fine-tune placement by 0.1s increments and choose a color swatch (amber/cyan/pink/green/purple) by section or instrument." },
          { num: 3, label: "Delete, Jump & Save", desc: "⏱ Go to Time seeks playhead & players right onto the beat; Save re-calculates relative prompt previews immediately." }
        ]
      },
      cards: [
        {
          title: "Prompt Cue Tag Formats Supported",
          bullets: [
            "<b><code>&lt;Marker Name&gt;</code></b>: Expands to relative offset inside the clip (e.g. `2.40s`, accounting for Pre-Roll Head Padding!).",
            "<b><code>&lt;Marker Name:frame&gt;</code> / <code>:f</code></b>: Inserts relative frame number (`frame 58` or raw `58`), ideal inside Modular `Musicians` / `Performance` actions."
          ]
        }
      ]
    },

    "sub-split-scene": {
      group: "Sub-Windows & Tools",
      icon: "✂️",
      title: "Split Scene Dialog",
      summary:
        "Splits any unlocked scene cleanly into two contiguous parts (`S02a` / `S02b` or `_part1` / `_part2`), auto-seeding distinct seeds and resetting internal seam padding.",
      workflowRole: "<b>Workflow Role (Step 4 &amp; Optimization):</b> Keep scenes compact (e.g. `<=9–10s`) to prevent slow multi-window diffusion or hit single-window `#19 MSR` ceilings.",
      figure: {
        src: "help_img/sub_split_scene.png",
        caption: "Split Scene Dialog — Playhead/Mid Snap & Live Part 1 / Part 2 Split Preview",
        legend: [
          { num: 1, label: "Split Timestamp (s)", desc: "Enter any cut timestamp strictly inside the selected scene's bounds (highlighted range shown above)." },
          { num: 2, label: "⏱ Playhead & ➗ Mid Snaps", desc: "Snap immediately to your current audio playhead position (if inside scene) or an exact 50/50 midpoint." },
          { num: 3, label: "Live Split Summary", desc: "Shows exact resulting lengths of Part 1 and Part 2 before committing." }
        ]
      },
      cards: [
        {
          title: "Clean Split Guarantees",
          bullets: [
            "Part 1 inherits the Start Anchor (`End Anchor` & internal tail pad reset cleanly to `0s`); Part 2 inherits outer tail padding and increments its seed by `+1`.",
            "Remember to swap Part 2's Start Anchor to a fresh angle or closing frame if you want an editorial cut instead of continuing from Part 1's opening still."
          ]
        }
      ]
    },

    "sub-duet-repair": {
      group: "Sub-Windows & Tools",
      icon: "👄",
      title: "Lip-Sync & Cropped-ROI Duet Repair",
      summary:
        "Surgical post-render repair drawer that re-synthesizes only one performer or dragged ROI crop over an existing rendered clip — saving the repaired composite as a new Take.",
      workflowRole: "<b>Workflow Role (Step 7 — Polish):</b> Fix mouth sync or drift on one half of a shot without touching the good half or re-running Pass 1.",
      figure: {
        src: "help_img/sub_duet_takes_repair.png",
        caption: "Scene Takes Vault, Late AI Upscale, Cropped-ROI Lip-Sync Repair & Synced Clip Preview",
        legend: [
          { num: 1, label: "Scene Takes Vault", desc: "Audit historical Pass 1 / Pass 2 / Solo renders (`★ ACTIVE` badge, Res, Model, Seed) and click ▶ Preview or ↺ Use." },
          { num: 2, label: "2x AI Upscale & 1x Filter", desc: "Apply FlashVSR+ x2, SeedVR2 x2, or 1x H3 Face Refiner to the active take with ✨ Upscale / Filter — zero re-diffusion." },
          { num: 3, label: "👄 Fix Lip-Sync ROI Drawer", desc: "Choose Side (Right P2 / Left P1 / Custom Box), ROI Scope (Half Split / Tight Singer / Custom), Audio Stem & Backend → ▶ Run Repair." },
          { num: 4, label: "Clip Status & 📥 Import Clip", desc: "Import external MP4/MOV/WebM videos (e.g. Google Flow/Veo) directly as normalized active Takes in the vault." },
          { num: 5, label: "Interactive Guides Overlay", desc: "When Guides are On, drag the vertical green Split X seam or Custom ROI corners right over the clip preview!" }
        ]
      },
      cards: [
        {
          title: "Engine & ROI Trade-Off Workflow",
          bullets: [
            "<b>Interactive Custom ROI Box:</b> Select `Custom Box` (or ensure `📐 Guides: On`) and drag/resize the emerald bounding box tightly around the face on the preview player (`x0,y0,x1,y1` updates live).",
            "<b>Best Engine Picks:</b> Use <b>☁️ fal.ai Sync-v2 (`$0.05/s`)</b> for ultra-clean tight mouth/face lip-sync repair without seam pulsing; use <b>🖥️ Local GPU (`$0 ROI`)</b> `Half Split` on static camera shots (narrow Local `Tight/Custom` crops can exhibit a ~0.7s brightness pulse on camera moves)."
          ]
        }
      ]
    },

    "sub-scene-takes": {
      group: "Sub-Windows & Tools",
      icon: "🎬",
      title: "Scene Takes Vault & Late AI Upscaling",
      summary:
        "Archives every generated, repaired, upscaled, or imported video take per scene with parameter diffs (`Take Diff Summary`) and post-render 2x/1x refinement.",
      workflowRole: "<b>Workflow Role (Step 7):</b> Experiment boldly across seeds or upscalers knowing every previous clip remains one click (`↺ Use`) away.",
      figure: {
        src: "help_img/sub_duet_takes_repair.png",
        caption: "Scene Takes Vault Cards, Late 2x Spatial Upscaler, 1x AI Refiner & Clip Player",
        legend: [
          { num: 1, label: "Versioned Take Cards", desc: "Inspect Take #, Pass (P1/P2), resolution, model, seed & size; click ▶ Preview to load any vault take without overwriting Active." },
          { num: 2, label: "Late Upscale & 1x Polish Bar", desc: "Pick 2x Super-Res (FlashVSR+ / SeedVR2) and/or 1x Filter (H3 Face Refine) + Backend (Local/fal) and click ✨ Upscale / Filter." },
          { num: 3, label: "👄 Fix Lip-Sync Launcher", desc: "Toggles the Cropped-ROI repair drawer directly below for targeted facial mouth-sync fixes." },
          { num: 4, label: "📥 Import Clip Button", desc: "Drop external renders straight into this vault as versioned active takes." },
          { num: 5, label: "Live Parameter Diff & Guides", desc: "Below the upscale bar, Take Diff highlights prompt, seed, or timing drift vs. the active clip on disk." }
        ]
      },
      cards: [
        {
          title: "Zero-Regeneration Upscale Workflow",
          bullets: [
            "1. Render drafts quickly at `960x544` or `1344x768` until choreography and lip-sync look great.",
            "2. Select <b>FlashVSR+ Turbo x2</b> or <b>SeedVR2 x2</b> (plus optional <b>H3 Face Refine 1x</b>) right inside the Takes Tray and click <b>✨ Upscale / Filter</b>.",
            "3. Both the original draft AND the newly upscaled high-res take remain safely in the Vault!"
          ]
        }
      ]
    },

    "sub-clip-import": {
      group: "Sub-Windows & Tools",
      icon: "📥",
      title: "Rendered Clip Preview & External Import",
      summary:
        "Timeline-locked clip preview player supporting One-Click External MP4/MOV/WebM Import (Google Flow, Veo, Runway, Blender, custom VFX) into Studio's Render Vault.",
      workflowRole: "<b>Workflow Role (Step 7):</b> Mix AI-generated Wan2GP/cloud scenes cleanly with hero external shots inside the exact same Master stitch pipeline.",
      figure: {
        src: "help_img/sub_duet_takes_repair.png",
        caption: "Clip Preview Header, 📥 Import Clip Action & Interactive Overlay Player",
        legend: [
          { num: 4, label: "📥 Import Clip & Status Pill", desc: "Accepts MP4/MOV/WebM/MKV, normalizes cleanly to FPS & project aspect, registers as active Take, and shows duration warnings if shorter." },
          { num: 5, label: "Timeline-Synced Video Player", desc: "Automatically tracks waveform scrubbing and draws Split-X / ROI boxes on Two-Pass Duet clips when Guides are On." }
        ]
      },
      cards: [
        {
          title: "Import Tips",
          bullets: [
            "<b>Auto-Normalization:</b> Imported clips are normalized safely and added to the <b>Scene Takes Vault</b> so you can still roll back to earlier Studio takes or run <b>1x H3 Face Refine / FlashVSR+</b> on top of them!",
            "Unlock the scene first (`🔓`) if `📥 Import Clip` appears disabled."
          ]
        }
      ]
    },

    "sub-cloud": {
      group: "Sub-Windows & Tools",
      icon: "☁️",
      title: "Cloud Rendering & Execution Routing (fal.ai / MiniMax)",
      summary:
        "Offload heavy high-res scenes, long batches, or clean lip-sync repairs to cloud GPUs using Windows DPAPI-encrypted API keys shared across all projects.",
      workflowRole: "<b>Workflow Role (Steps 5 &amp; 6):</b> Keep API secrets off disk JSONs while routing jobs flexibly across Local GPU, `fal.ai`, and `MiniMax Direct API`.",
      figure: {
        src: "help_img/tab_settings_models_cloud.png",
        caption: "Cloud Rendering Settings — Backends, Shared DPAPI Keys, Connection Tests & Precedence",
        legend: [
          { num: 1, label: "Project Default Profiles", desc: "Chooses base Stage 1 & Stage 2 model profiles inside project JSON." },
          { num: 2, label: "Stage 2 Spatial Upscale", desc: "Runs locally or via configured Late AI Upscale Backend (`fal.ai SeedVR2 / FlashVSR`)." },
          { num: 5, label: "☁️ Cloud Rendering Card", desc: "Sets Project Default vs Machine Fallback backends, Custom Wan2GP fal App ID, and DPAPI-encrypted `fal.ai` & `MiniMax` keys with 🧪 Test buttons." }
        ]
      },
      cards: [
        {
          title: "Backend Routing Precedence (Highest → Lowest)",
          bullets: [
            "<b>1. Dedicated Cloud Model Profile</b> (`fal_*` or `minimax_api_*` model locks its backend automatically).",
            "<b>2. Render Console Per-Row Override</b> (temporary per-pass override dropdown right inside Queue table).",
            "<b>3. Scene / Duet Pass Override</b> (`scene.backend`, `scene.backend_m`, or `scene.backend_f`).",
            "<b>4. Project Default Execution Backend</b> (`Project &amp; Models → Cloud Rendering`).",
            "<b>5. Machine Fallback Backend</b> (global default stored encrypted per Windows user)."
          ]
        },
        {
          title: "Parallelism & Cost Controls",
          bullets: [
            "In <b>🚀 Render Queue</b>, enable `☁️ fal.ai` and/or `🎥 MiniMax` checkboxes alongside `🖥️ Local` and set parallel spinners (`× 1–40` / `× 1–30`). The Pending hero card displays calibrated `~USD` totals and auto-chunking (`· 2x`) before you click `▶ Run`."
          ]
        }
      ]
    },

    "sub-model-compat": {
      group: "Sub-Windows & Tools",
      icon: "⚠️",
      title: "Model & Setting Compatibility Warnings",
      summary:
        "Pre-flight guards catch conflicting model/mode/ROI combinations before rendering wastes hours of GPU time or cloud credits.",
      workflowRole: "<b>Workflow Role (Step 5):</b> Understand the exact engineering reason behind each pop-up warning and pick the cleanest fix in seconds.",
      cards: [
        {
          title: "Common Warnings & Exact Fixes",
          bullets: [
            "<b>`LTX-2.5 MSR (#19)` Scene Length &gt; ~10s:</b> MSR omits sliding-window chunking. <b>Fix:</b> Click `✂️ Split (S)` to keep cuts ≤10s, or switch to <b>`#20 LTX-2.5 Ingredients`</b> / <b>`#14 Distilled`</b> for sliding windows.",
            "<b>`LTX-2.5 MSR (#19)` on Two-Pass Pass 2:</b> MSR forbids `video_guide`/`video_mask` inpainting. <b>Fix:</b> Use `#1`/`#9` MiniMax H3 or `#14`/`#16`/`#20` for Pass 2.",
            "<b>End Anchor + Cloud Lip-Sync Audio:</b> Direct MiniMax &amp; standard `fal.ai` audio I2V endpoints accept Start Image OR First/Last blend frames, not Start+End+Vocal sync simultaneously. <b>Fix:</b> Clear End Anchor (`✕`), or route that scene to <b>Local GPU</b>.",
            "<b>LTX-2 Pass 2 (`MVGA`) Seam Across Split X:</b> LTX-2 Inpainting IC-LoRA blends ~10% crop width across Split X and can split crossing limbs/instruments. <b>Fix:</b> Keep singers clear of Split X, or use `#1`/`#9` MiniMax H3 / `Stereo Duet (Method A)`.",
            "<b>Local Tight/Custom ROI Flicker &amp; MiniMax Pass 2 Camera Drift:</b> Local narrow ROI crops can pulse brightness every ~0.7s, and MiniMax API ignores Pass 1 camera movement. <b>Fix:</b> Use <b>Full Frame Pass 2 (Local)</b> or <b>☁️ fal.ai Sync-v2 ROI</b>."
          ]
        }
      ]
    },

    "sub-seamless-chain": {
      group: "Sub-Windows & Tools",
      icon: "🔗",
      title: "Seamless Continuity & Intra-Scene Sub-Chunks",
      summary:
        "Join scenes smoothly (`Continue From`) or subdivide a long scene into independently re-rollable sub-chunks (e.g. 20s → 4 × 5s) using multi-frame lossless tails (`18f` H3 / `9f` LTX-2) instead of static single-frame cuts.",
      workflowRole: "<b>Workflow Role (Steps 4–6):</b> Eliminate motion freezes, color shifts, and multi-hop texture sharpening across MiniMax H3, LTX-2, and Wan 2.2 local single-pass scenes.",
      cards: [
        {
          title: "Key Features",
          bullets: [
            "<b>Lossless Multi-Frame Tail Continuation:</b> Automatically feeds Wan2GP's native `video_source` overlap (`18f`/`35f` for H3, `9f`/`17f` for LTX-2) + continuous stem `audio_guide` across joins and aligns boundaries via `refresh_pin`.",
            "<b>`target_frame` Color Match &amp; `H3ChainNormalize`:</b> Matches each continuation's opening color/luminance to the prior frame (with optional decay for lighting shifts) and clamps excess Laplacian sharpening buildup.",
            "<b>Incremental Sub-Chunks (`▶ Render from Ck`):</b> Edit Chunk 3's prompt/seed and re-render only Chunks 3–4, or click <b>✨ Re-Stitch Chunks Now</b> to tune color/texture settings with zero GPU re-rendering."
          ]
        }
      ]
    }
  };

  window.MVG_HELP_TOPICS = Object.assign(window.MVG_HELP_TOPICS || {}, SUBWINDOW_TOPICS);
})();
