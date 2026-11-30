/**
 * Help Topic Content — Getting Started, Core Concepts, and Main Workspace Tabs
 */
(function () {
  "use strict";

  const WORKFLOW_STEPS = [
    {
      step: "Step 1",
      title: "Create a Project & Prepare Audio Stems",
      tab: "settings",
      jumpLabel: "Open Project & Models →",
      bullets: [
        "Click <b>+ New Project</b> in the top bar (creates `projects/&lt;slug&gt;/` and config JSON) or switch projects via the dropdown.",
        "Copy your master song (`audio/master_audio.flac/.mp3/.wav`) plus optional isolated vocal stems (`lead_vocal.wav`, `male.wav`, `female.wav`) into `projects/&lt;slug&gt;/audio/`, then click <b>🔄 Refresh</b> in the header.",
        "In <b>⚙️ Project &amp; Models</b>, verify <b>Master Audio Path</b>, <b>FPS</b>, fade-out timing, default diffusion size, and Master delivery resolution."
      ]
    },
    {
      step: "Step 2",
      title: "Build Characters, Wardrobe Looks & Cutouts (Optional)",
      tab: "characters",
      jumpLabel: "Open Characters & Refs →",
      bullets: [
        "Add recurring <b>Characters</b>, <b>Ensembles</b>, or <b>Objects/Props</b> with permanent traits and wardrobe look tags (e.g. `@elena_stage`).",
        "Populate references 3 ways: <b>+ Upload Image</b>, <b>📸 Crop from Clip</b> (grab stills from rendered MP4s), or the inline <b>AI Reference Generator</b> (`1–99` takes).",
        "Click <b>✂️ Mask</b> on any look photo to run YOLO/SAM3/BiRefNet extraction and save a clean white-background cutout for multi-subject video models (`#19 MSR`, `#20 Ingredients`)."
      ]
    },
    {
      step: "Step 3",
      title: "Create Stage 1 Scene Anchors (Generate or Import)",
      tab: "anchors",
      jumpLabel: "Open Scene Anchors →",
      bullets: [
        "Anchors (`A01`, `A02`, …) lock framing, lighting, and costume at Frame 0 of each scene (and optionally Frame Last via <b>End Anchor</b>).",
        "<b>Option A — AI Generation:</b> Write prompts with `@character` chips, `✨ Prefill from Scene...`, and per-anchor <b>Source Images</b> (`&lt;imageN&gt;`), then roll `1–99` takes in the card or <b>🖼️ Takes Gallery</b>.",
        "<b>Option B — Custom Stills:</b> Drag &amp; drop PNG/JPG files onto any anchor thumbnail, click <b>📁 Import</b>, or drop `A01_*.jpg` directly into `work/anchors/` and click <b>🔄 Scan</b>."
      ]
    },
    {
      step: "Step 4",
      title: "Slice Timeline Waveform, Place Cue Markers & Assign Scenes",
      tab: "timeline",
      jumpLabel: "Return to Timeline →",
      bullets: [
        "Play (`Space`), scrub the ruler, double-click the ruler (or press `M`) to add named <b>Cue Markers</b>, and press `S` (or drag scene boundary handles) to build a zero-gap timeline.",
        "Click any block on the <b>Quick-Jump Minimap</b> or waveform to edit it in the <b>Scene Inspector</b>, or open <b>📋 Scenes</b> for fast whole-song auditing and batch overrides.",
        "Pick each scene's <b>Mode</b> (`Solo`, `Stereo Duet Method A`, `Two-Pass Duet Split Screen`, or `Ambient/Cutaway Silent`), <b>Audio Stem</b>, and Start/End Anchors."
      ]
    },
    {
      step: "Step 5",
      title: "Tune Prompts, Overrides & Local vs. Cloud Routing",
      tab: "timeline",
      jumpLabel: "Focus Scene Inspector →",
      bullets: [
        "Author in <b>📝 Raw Prompt</b> or <b>🧩 Modular Components</b> (`Camera`, `Atmosphere`, `Performance`, `Musicians`, `Soundscape`), inserting `&lt;marker&gt;` / `&lt;marker:frame&gt;` beat cues and <b>Scene Negative Prompts</b>.",
        "Watch the header `⏱️ Est:` badge to catch expensive multi-window spills or >10s <b>MSR (#19)</b> limits early — split long cuts in half to halve render times.",
        "Enter Windows DPAPI-encrypted <b>fal.ai</b> or <b>MiniMax</b> keys in <b>Project &amp; Models → Cloud Rendering</b> to offload heavy scenes or Run Parallel batches alongside your local GPU."
      ]
    },
    {
      step: "Step 6",
      title: "Stage 2 — Execute Render Queue Across Engines",
      tab: "console",
      jumpLabel: "Open Render Queue →",
      bullets: [
        "Save changes (`💾 Save Changes`, archiving a snapshot in `backup/`), then click <b>➕ Queue Missing / Changed</b> so content hashes enqueue only edited or unrendered passes.",
        "Check enabled engines (<b>🖥️ Local</b>, <b>☁️ fal.ai × N</b>, <b>🎥 MiniMax × N</b>), drag `⠿` to prioritize hero shots, or override any row's engine inline before hitting <b>▶ Run</b>.",
        "Pre-render safety snapshots auto-save to <b>🏛️ Vault</b> before runs, and local CUDA OOM automatically triggers one clean recovery retry."
      ]
    },
    {
      step: "Step 7",
      title: "Audition Takes, Upscale/Repair & Stitch Master Video",
      tab: "master",
      jumpLabel: "Open Master Video →",
      bullets: [
        "Compare generations in the <b>🎬 Scene Takes Vault</b>, restore alternates at zero cost, run <b>FlashVSR+/SeedVR2 2x</b> or <b>1x Face Refine</b>, or import external clips (`📥 Import Clip`).",
        "Fix off-sync duet mouths surgically with <b>👄 Fix Lip-Sync</b> (Half Split, Tight Singer, or custom dragged ROI box on Local/`fal.ai`/MiniMax).",
        "Click `↻` on any scene block to loop that cut inside <b>📺 Master Video</b>, review with live anchor placeholders if still staging, and click <b>🧵 Stitch Master Video</b> for your final 1080p/4K MP4."
      ]
    }
  ];

  const TOPICS = {
    "getting-started": {
      group: "Getting Started",
      icon: "🧭",
      title: "Basics & End-to-End Workflow",
      summary:
        "Music Video Generation Studio turns a song + character refs into timeline-locked AI scenes, renders passes locally (Wan2GP) or via cloud APIs, and stitches an audio-synced 1080p/4K Master MP4.",
      callout:
        "Click any contextual <b>?</b> button (or press <b>F1</b>) to jump straight to the guide for the tab or pop-up you are using. Click any annotated screenshot to zoom in full-screen.",
      showChecklist: true,
      figure: {
        src: "help_img/overview_studio.png",
        caption: "Studio Workspace Overview — Header Navigation, Top Timeline, Scene Inspector & Active Tab Pane",
        legend: [
          { num: 1, label: "Navigation Tabs", desc: "Switch workspace panels (Timeline returns full-width; click an active tab again to collapse the side pane)." },
          { num: 2, label: "Project & Save Controls", desc: "Switch projects, rescan audio/clips/anchors from disk (🔄 Refresh), create new projects, or 💾 Save Changes cleanly." },
          { num: 3, label: "Global Help (F1) & Vault", desc: "Reopen this guide anytime or press F1 for context-aware help." },
          { num: 4, label: "Timeline & Jump Minimap", desc: "Waveform, cue marker flags, scene cut boundaries, and rendered filmstrips vs. Stage 1 anchors." },
          { num: 5, label: "Scene Inspector", desc: "Full parameter, anchor, filter, prompt, takes vault, and clip preview editor for the active scene." },
          { num: 6, label: "Workspace Splitter", desc: "Drag horizontally to resize Inspector vs. side tab width; double-click to reset default balance." },
          { num: 7, label: "Side Tab Workspace", desc: "Displays Scenes, Characters, Anchors, Settings, Render Console, or Master Video alongside the Inspector." }
        ]
      },
      steps: WORKFLOW_STEPS,
      cards: [
        {
          title: "Global Navigation & Keyboard Shortcuts",
          bullets: [
            "<b><code>Space</code></b>: Play / Pause master audio synced with Scene Clip or Master Video players (outside text inputs).",
            "<b><code>M</code> / Double-Click Ruler</b>: Drop a named Timeline Cue Marker at playhead/click timestamp.",
            "<b><code>S</code> / <code>Del</code></b>: Open Split Scene dialog at playhead / Delete selected scene cleanly without gaps.",
            "<b><code>Ctrl+Z</code> / <code>Ctrl+Y</code></b>: Multi-step Undo / Redo across timeline boundaries, prompts, settings, anchors, and characters.",
            "<b><code>F1</code> / <code>Esc</code></b>: Open contextual Help for whichever tab or modal is focused / Close active Help or Zoom viewer."
          ]
        }
      ]
    },

    "concept-modes": {
      group: "Getting Started",
      icon: "🎛️",
      title: "Scene Modes, Models, Prompts & Quality Ladder",
      summary:
        "Understanding Studio's four scene synthesis modes, prompt compilation variables, model window limits, and late upscaling lets you iterate cheaply and ship crisp 1080p/4K cuts.",
      cards: [
        {
          title: "Choosing the Right Scene Mode",
          bullets: [
            "<b>Solo Performance (`solo`):</b> Single pass driven by one stem (e.g. `lead_vocal.wav`) for focused singing or close-ups.",
            "<b>Stereo Duet (`duet_method_a`):</b> Single pass fed L/R stereo stems (`stem_m` Left, `stem_f` Right). Best when duet performers cross frame center or physically interact.",
            "<b>Two-Pass Duet (`duet_method_b`):</b> Renders Left performer first (Pass 1), then uses Pass 1 video + Split Boundary X / ROI mask + right stem for Pass 2. Strongest individual lip-sync and per-pass model/engine control.",
            "<b>Ambient / Cutaway (`silent_locked`):</b> Non-singing atmospheric shot, B-roll, dance break, or band cutaway using the silent stem."
          ]
        },
        {
          title: "Prompts, `@character`, `{VAR}`, `<imageN>` & `<marker>` Cues",
          bullets: [
            "<b>Modular Components:</b> Splits your prompt into structured <i>Camera</i>, <i>Atmosphere</i>, <i>Performance</i>, <i>Musicians</i>, and <i>Soundscape</i> fields compiled into H3/LTX-2 format automatically.",
            "<b><code>@character_look</code>:</b> Injects permanent physical traits + wardrobe text AND automatically attaches reference photos to supported models (`#9-#13`, `#19 MSR`, `#20 Ingredients`, Stage 1 Anchors).",
            "<b><code>{VAR}</code> &amp; <code>&lt;imageN&gt;</code>:</b> Expand custom JSON variables and positionally bind attached source photos (`&lt;image1&gt;`, `&lt;Picture 1&gt;`).",
            "<b><code>&lt;marker&gt;</code> Timing Tags:</b> Expand dynamically to scene-relative seconds (`+2.40s`) or frames (`&lt;cue:frame&gt;`) — adjusting scene timing or padding updates compiled offsets automatically!"
          ]
        },
        {
          title: "Resolution Ladder, Sliding Windows & Safe Rollbacks",
          bullets: [
            "<b>Fast Iteration Workflow:</b> Draft scenes fast at `540p`/`768p`, lock approved cuts with `🔒 Lock`, then upgrade winners via Stage 2 <b>2x AI Spatial Upsampling</b> (`FlashVSR+`/`SeedVR2`/`H3 VAE`) or Stage 3 Lanczos <b>1080p/4K</b> scaling.",
            "<b>Windowing Cliff (`⏱️ Est:`):</b> Models with sliding windows (`#1 H3`, `#14 LTX-2.5 Distilled`, `#20 Ingredients`) span longer scenes; <b>`#19 LTX-2.5 MSR`</b> has no sliding window (~10s ceiling). Use `✂️ Split` on long scenes to keep quality high and cut GPU time.",
            "<b>3-Tier Safety Net:</b> Tier 1 `Ctrl+Z` session undo → Tier 2 Scene/Anchor <b>Takes Vaults</b> (`↺ Use` / `↺ Revert`) → Tier 3 <b>🏛️ Vault Checkpoints</b> (zero-GPU full-project rollback)."
          ]
        }
      ]
    },

    "tab-timeline": {
      group: "Workspace Tabs",
      icon: "🎬",
      title: "Timeline & Waveform Bar",
      summary:
        "DAW-style top bar spanning the full song waveform, proportional Quick-Jump Minimap, staggered cue flags, scene filmstrips/anchors, and direct gapless cut editing.",
      workflowRole: "<b>Workflow Role (Step 4):</b> Lay out your entire song cleanly against the audio peaks before locking prompts and anchors.",
      figure: {
        src: "help_img/tab_timeline.png",
        caption: "Timeline & Transport Controls — Quick-Jump Minimap, Staggered Markers, Waveform & Scene Cuts",
        legend: [
          { num: 1, label: "Transport & Scene Buttons", desc: "Play/Pause (Space), Stop, current/total timecode, active scene badge, + Add Marker (M), + Add Scene, and Split (S)." },
          { num: 2, label: "Undo / Redo, Vault & Zoom", desc: "50-step Undo/Redo, 🏛️ Checkpoints Vault modal, Zoom slider (1.0x–3.5x), and Fit full song in width." },
          { num: 3, label: "Scene Quick-Jump Minimap", desc: "Full-width proportional strip colored by Mode (Blue Solo, Teal Stereo Duet, Purple Two-Pass, Amber Ambient) with ↻ Master Loop button." },
          { num: 4, label: "Ruler & Staggered Markers", desc: "2-lane cue flags avoid overlap. Double-click empty ruler to place a marker; click a flag to edit/nudge; click/drag ruler to scrub." },
          { num: 5, label: "Waveform & Cut Handles", desc: "Cyan boundary pill drags smoothly to adjust cut times with zero gap. Right-click drag anywhere to pan long zoomed timelines." },
          { num: 6, label: "Scene Blocks Track", desc: "Shows ▶ VIDEO 5-frame filmstrips once rendered, ⚓ AID anchors beforehand, top cyan stripe for Render Padding, and 🔒 locks." }
        ]
      },
      cards: [
        {
          title: "Step-by-Step Timeline Workflows",
          bullets: [
            "<b>Fast Song Blocking:</b> Click <b>Fit</b>, play the song (`Space`), tap `S` at structural transitions (verse, chorus, bridge), then nudge boundaries smoothly by dragging the seam handle.",
            "<b>Beat-Synced Cue Workflow:</b> Zoom in around a drum hit (`Zoom` slider), double-click the ruler above the waveform spike to add a marker, name it clearly (e.g. `Chorus Drop`), then insert it into prompts inside Scene Inspector.",
            "<b>Seamless Playback Sync:</b> Seeking anywhere on the ruler/waveform jumps both the Scene Clip Player (bottom left) and Master Video Player (Stage 3 tab) to the matching frame automatically."
          ]
        },
        {
          title: "Visual Status & Lock Indicators",
          bullets: [
            "<b>Header Badges:</b> `⚓ A01` = unrendered anchor placeholder; `▶ Q` = pending render; `⚡ RENDER` = active job; `▶ VIDEO` = active rendered clip on disk.",
            "<b>Locked Scenes (`🔒`):</b> Amber outline blocks boundary drags next to locked scenes so approved timings cannot shift accidentally."
          ]
        }
      ],
      jumpTab: "timeline",
      jumpLabel: "Focus Timeline"
    },

    "sub-inspector": {
      group: "Workspace Tabs",
      icon: "🎚️",
      title: "Scene Inspector (Lower Left)",
      summary:
        "Tabbed per-scene control surface for whichever block is selected above — cleanly split into Render Settings, Prompt, Chunks, and Takes.",
      workflowRole: "<b>Workflow Role (Steps 4–7):</b> Dial in visual anchors, render overrides, prompts/markers, seamless sub-chunks, takes vault, and synced playback without clutter.",
      figure: {
        src: "help_img/sub_inspector.png",
        caption: "Scene Inspector Tabs — Render Settings, Prompt, Chunks & Takes",
        legend: [
          { num: 1, label: "Header, Est Badge & Actions", desc: "⏱️ Est shows quantized frames, window count & split-time savings on hover. Revert resets unrendered edits; Lock, Audio audition, Duplicate, Delete." },
          { num: 2, label: "⚙️ Render Settings — Start/End Anchors", desc: "Mode, Start Anchor (with 🎨 Edit/Gen & ✨ New), and optional End Anchor (with 🔗 Match Next) for seamless transitions." },
          { num: 3, label: "⚙️ Render Settings — Model, Engine & Upsampling", desc: "Override Project defaults per scene (Custom Override badges). Shows Two-Pass Duet P1/P2 cards and links Direct Refs when MSR/Ingredients/Ref2VA is active." },
          { num: 4, label: "⚙️ Render Settings — Timing, Handles & 1x Filters", desc: "Scene timing, audio stems, seeds, Split Boundary X, pre/post padding handles, and 1x AI Refiner / grain / color EQ filters." },
          { num: 5, label: "📝 Prompt Tab", desc: "Markers in scene, Raw vs. Modular Components editor, Direct Subject/Ingredients refs (`#sceneDirectRefsHost`), and Inherit/Override Negatives." },
          { num: 6, label: "🔗 Chunks & 🎬 Takes Tabs", desc: "Chunks configures upstream continuity & intra-scene sub-chunks; Takes houses Render Vault versions, Upscale/1x Refiner, 👄 Fix Lip-Sync & Clip Preview/Import." }
        ]
      },
      cards: [
        {
          title: "Mode-Specific & Reference Capabilities",
          bullets: [
            "<b>Two-Pass Duet Panel (`#duetPassEngineHost`):</b> Sets independent `P1 Model/Engine` (Left) and `P2 Model/Engine` (Right), `Split Boundary X` (`0.10–0.90`), and `P2 ROI` scope (`Full Frame`, `Half Split`, `Tight Singer`, `Custom Box`).",
            "<b>Direct Scene Reference Panel (`#sceneDirectRefsHost`):</b> Appears automatically for `#19 LTX-2.5 MSR` (`up to 4 subjects`, plus Start Anchor `BG Slot 1` vs `Ignored` toggle), `#20/#21 Ingredients` (`up to 6 pieces`), and `#9-#13 MiniMax Ref2VA`.",
            "<b>`↺ Revert to Rendered`:</b> Appears when a rendered scene has dirty/outdated parameter edits vs. its active Take on disk — click to restore exact rendered settings without losing disk media."
          ]
        },
        {
          title: "Modular Components & Prompt Safety Workflow",
          bullets: [
            "Click <b>🧩 Modular Components</b> to separate Camera presets (`Tripod Locked`, `Slow Push-In`, `Subtle Orbit`, `Wide Master`), Atmosphere, Performance (Pass 1 & 2 separately in duets, optional `🔗 Shared Camera`), Musicians, and Soundscape presets, with live `👁️ Preview Compiled H3 Engine Prompt`.",
            "Click <b>🚫 Scene Negative Prompt</b> presets (`+ Lock Camera`, `+ No Singing`, `+ No Extra People`, `+ Anti-Artifact`) or switch Mode from <i>Inherit &amp; Combine</i> to <i>Override</i> when a shot needs a clean slate."
          ]
        }
      ],
      jumpTab: "timeline",
      jumpLabel: "Open Scene Inspector"
    },

    "tab-scenes": {
      group: "Workspace Tabs",
      icon: "📋",
      title: "Scenes Tab (Multi-Scene Batch Editor)",
      summary:
        "Full-song vertical card dashboard mirroring every Inspector setting bidirectionally so you can filter, compare, and batch-edit scenes rapidly.",
      workflowRole: "<b>Workflow Role (Steps 4 &amp; 6):</b> Audit all cuts, stems, models, backends, and lock statuses across the entire music video in seconds.",
      figure: {
        src: "help_img/tab_scenes.png",
        caption: "Scenes Tab — Filter Pills, Batch Expand Toggles, Inline Visual Anchor Pickers & Per-Card Controls",
        legend: [
          { num: 1, label: "Filter Pills & Live Search", desc: "Filter by All, Needs Render (N), Duets, Silent, Locked, or Unlocked; search filters scene IDs, anchor IDs, and prompt text." },
          { num: 2, label: "Batch Expand & Split Toggle", desc: "Expand/collapse all Filters or Prompts in one click, toggle ⇄ Split w/ Inspector vs. ⤢ Full Width, or + Add Scene." },
          { num: 3, label: "Visual Start / End Anchor Picker", desc: "Click thumbnail to open visual anchor grid popover (with ✨ New Anchor & 🎨 Edit/Gen) or expand + End Anchor (Blend)." },
          { num: 4, label: "Inline Settings & Pass Overrides", desc: "Change Mode, Split X, Audio Stems, Backend, Video Model, Resolution, Upsampling, and Two-Pass Pass 1/2 cards per scene." },
          { num: 5, label: "Collapsible Drawers", desc: "Per-card drawers for Padding/Filters, Raw/Modular Prompt & Negative editor, and inline 🎬 Takes Vault (with embedded video preview!)." },
          { num: 6, label: "Card Quick Actions", desc: "🔁 Repeat (loops cut in Master Video), 🔓 Lock / 🔒 Locked, ↺ Revert, 📋 Duplicate, and 🗑️ Delete." }
        ]
      },
      cards: [
        {
          title: "Fast Multi-Scene Auditing Workflows",
          bullets: [
            "<b>Queue Readiness Sweep:</b> Click <b>Needs Render</b> pill to isolate every unrendered or edited card, verify stems &amp; models across all of them in one scroll, then switch straight to <b>🚀 Render Queue</b>.",
            "<b>Locking Finished Cuts:</b> As you approve clips via the inline <b>🎬 Takes Vault</b> drawer (`▶ Preview` / `↺ Use`), click <b>🔒 Lock</b> on each card and switch to <b>Unlocked</b> filter to work only on remaining shots.",
            "<b>Bidirectional Live Sync:</b> Typing or toggling overrides in <b>📋 Scenes</b> updates the Timeline and Inspector instantaneously (preserving undo snapshots)."
          ]
        }
      ],
      jumpTab: "scenes",
      jumpLabel: "Open Scenes Tab"
    },

    "tab-characters": {
      group: "Workspace Tabs",
      icon: "👤",
      title: "Characters & Reference Library Tab",
      summary:
        "Manage recurring performers, ensembles, props, multi-outfit `@tag` looks, frame captures, AI-generated look takes, and clean white-background cutout masks.",
      workflowRole: "<b>Workflow Role (Step 2):</b> Establish visual identity assets once so every Anchor and Video prompt stays consistent with zero manual path wrangling.",
      figure: {
        src: "help_img/tab_characters.png",
        caption: "Characters & Reference Library — Roster, Traits, Wardrobe Looks, Cutout Masks & AI Ref Generator",
        legend: [
          { num: 1, label: "Entity Roster", desc: "Switch between Characters (leads), Ensembles (band/crowd), and Objects (instruments/props); shows active look & scene counts." },
          { num: 2, label: "Identity Traits & Usage", desc: "Edit Display Name, Kind, Default Look, and Permanent Physical Traits; click bottom Appears in Scenes pills to jump straight to that scene." },
          { num: 3, label: "Wardrobe Look & @tag Token", desc: "Define multiple outfits per character (e.g. @elena_stage); typing @ in any prompt opens caret-aware autocomplete & attaches images." },
          { num: 4, label: "Ref Strip, Crop & ✂️ Mask", desc: "+ Upload Image, 📸 Crop from Clip, Show Masks toggle, and per-image ✂️ Mask / ✓ Cut cutout toggle or 🔮 MSR preview." },
          { num: 5, label: "AI Reference Image Generator", desc: "✨ Build from Traits & Look prompt, roll 1–99 look takes (CHAR:eid:lid:xN), ✓ Use in look, or + Anchor to promote a take to Stage 1." }
        ]
      },
      cards: [
        {
          title: "3 Workflows to Populate Character References",
          bullets: [
            "<b>1. Upload Photos:</b> Drop in turnaround sheets or reference portraits via <b>+ Upload Image</b>.",
            "<b>2. Generate Synthetic Look Sheets:</b> Inside the card's <b>🎨 AI Reference Image Generator</b>, click <b>✨ Build from Traits &amp; Look</b>, pick an anchor model (`Q-Image` / `Flux` / `fal.ai`), roll `2–4` takes, inspect in Lightbox, and click <b>✓ Use</b>.",
            "<b>3. Lock Continuity From Early Renders:</b> Click <b>📸 Crop from Clip</b> to capture an exact facial lighting frame from `S01` and feed it into later chorus or close-up shots.",
            "<b>Pro Tip (`✂️ Mask`):</b> For busy stage backgrounds, extract a clean white-backdrop cutout so <b>LTX-2.5 MSR (#19)</b> or <b>Ingredients (#20)</b> isolates the performer cleanly without background bleed (`✓ Cut` / `↺ Raw` toggles anytime)."
          ]
        }
      ],
      jumpTab: "characters",
      jumpLabel: "Open Characters & Refs"
    },

    "tab-anchors": {
      group: "Workspace Tabs",
      icon: "🖼️",
      title: "Scene Anchors Tab (Stage 1)",
      summary:
        "Design, prompt, import, and version-manage every Stage 1 opening/ending still frame (`A01`, `A02`, …) that anchors video diffusion geometry and wardrobe.",
      workflowRole: "<b>Workflow Role (Step 3):</b> Lock clean starting compositions before running expensive Stage 2 video passes.",
      figure: {
        src: "help_img/tab_anchors.png",
        caption: "Scene Anchors Studio — Toolbar Actions, Anchor Card Anatomy, Source Images & Inline Takes Vault",
        legend: [
          { num: 1, label: "Global Anchor Toolbar", desc: "Set Default Anchor Res, + New Anchor, ✨ New from Scene, ⚡ Generate Missing (N), ⚡ Regenerate All, and 🔄 Scan disk folder." },
          { num: 2, label: "Thumbnail & Drop Zone", desc: "Shows On Disk / Missing pill. Click thumbnail to inspect takes fullscreen in Lightbox; drag/drop JPG/PNG directly to replace." },
          { num: 3, label: "Mini-Tools & Scene Usage", desc: "Rename filename (auto-syncs scenes), 🖼️ Takes Gallery, 📁 Import file, 📋 Duplicate, 🎲 Seed, 🗑️ Delete; click Used in pills to jump to scene." },
          { num: 4, label: "Generator Settings & Specs", desc: "Override Stage 1 Model, Backend (Local/fal.ai), Resolution, and Seed; live summary shows ref capacity, step count & native tag style." },
          { num: 5, label: "Prompt, Prefill & @Chips", desc: "Type @character autocomplete, click @chip buttons to insert cast tags, or ✨ Prefill from Scene (strips motion/lip verbs cleanly)." },
          { num: 6, label: "Source Images System", desc: "Switch Auto (@character / Shared) vs. Custom vs. Text-Only; upload 📁 + Source, 📎 Pick Existing, manage 🗂 Library, click <imageN> to prompt." },
          { num: 7, label: "Inline Takes Strip", desc: "Browse past generations right on the card (✓ Use, + Anchor, 🗑) or click 🔍 Open Gallery (N) for the full sub-window." },
          { num: 8, label: "Batch Count & Generate", desc: "Set Takes 1–99, expand ⚙ Negative Prompt & External manual-skip checkbox, then click ⚡ Generate / Regenerate." }
        ]
      },
      cards: [
        {
          title: "Workflows: AI Generation vs. External Art Import",
          bullets: [
            "<b>Generating Variations Cleanly:</b> Type `@elena_stage`, optionally add lighting refs via <b>📁 + Source</b> or <b>📎 Pick Existing</b>, set batch count (`2–4`) and click <b>⚡ Generate</b> (runs immediately via queue/live status banner). Compare in <b>🖼️ Takes Gallery</b> and switch seeds effortlessly.",
            "<b>Importing Custom Still Frames:</b> Drag &amp; drop any JPG/PNG directly onto an anchor thumbnail (or click 📁 Import). If you copy `A05_Stage.jpg` manually into `work/anchors/`, click <b>🔄 Scan</b> — it appears immediately as `Disk Only` (usable right away, with <b>+ Register &amp; Edit</b> to add metadata).",
            "<b>Protecting Custom Imports:</b> Tick <b>External manual image</b> inside ⚙ Advanced so <b>⚡ Generate Missing</b> / <b>Regenerate All</b> never overwrites your hand-painted frame."
          ]
        }
      ],
      jumpTab: "anchors",
      jumpLabel: "Open Scene Anchors"
    },

    "tab-settings": {
      group: "Workspace Tabs",
      icon: "⚙️",
      title: "Project & Models Tab",
      summary:
        "Configure master audio paths, FPS/fades, GPU diffusion resolution vs. Stage 3 delivery scaling, default Stage 1/2 models, Stage 2/1x refiners, global negatives, and encrypted Cloud API keys.",
      workflowRole: "<b>Workflow Role (Steps 1 &amp; 5):</b> Configure global defaults once per project; individual scenes or queue items can still override them anytime.",
      figure: {
        src: "help_img/tab_settings_general.png",
        caption: "Project Configuration, GPU Diffusion Resolution Cards & Stage 3 Delivery Scaling",
        legend: [
          { num: 1, label: "Audio, FPS & Fade-Out", desc: "Master Audio datalist auto-scans audio/, FPS, Fade Out Duration, and optional Fade Out Complete At (fade before trailing song silence)." },
          { num: 2, label: "Render Overlap Handles", desc: "Defaults to 0s. Raise only if you want pre/post-roll frames rendered around cuts so minor timing nudges don't invalidate renders." },
          { num: 3, label: "GPU Diffusion Resolution Cards", desc: "Click Option 1 (480p Fast) through Option 6 (1088p Block-Aligned); Option 4 (1344x768) is the recommended native DiT sweet spot." },
          { num: 4, label: "Master Delivery & Auto-Stitch", desc: "Target Stage 3 export size (Match Render up to 4K 2160p), Lanczos/Bicubic/Spline filter, Sharpen, and Fast Preview vs Always Master queue stitch." }
        ]
      },
      secondaryFigure: {
        src: "help_img/tab_settings_models_cloud.png",
        caption: "Default Models, Stage 2 AI Spatial Upsampling, 1x AI Refiners, Global Negative & Cloud DPAPI Keys",
        legend: [
          { num: 1, label: "Default Anchor & Video Models", desc: "Sets default Stage 1 image model/res and Stage 2 video diffusion profile used unless a scene overrides them." },
          { num: 2, label: "Stage 2 AI Spatial Upsampling (>1x)", desc: "Runs FlashVSR+ x2, SeedVR2 x2, or H3 Detail VAE x1.5/x2 inside Wan2GP when diffusion width < 1536px." },
          { num: 3, label: "1x AI Refiners & Stage 3 Filters", desc: "Apply H3 Face Refiner / SeedVR2 1x / FlashVSR+ 1x (even at 1080p) plus Grain, Window Color Match, CAS Sharpen, Denoise & Deband." },
          { num: 4, label: "Global Video Negative Prompt", desc: "Inherited and combined automatically with every scene unless a scene sets Override mode." },
          { num: 5, label: "☁️ Cloud Rendering & DPAPI Keys", desc: "Configure Project Default / Machine Fallback backends, Custom fal App ID, and Windows DPAPI-encrypted fal.ai & MiniMax keys + 🧪 Test." }
        ]
      },
      cards: [
        {
          title: "Choosing a Resolution & Upscale Strategy",
          bullets: [
            "<b>Recommended Fast Production Path:</b> Set Diffusion Resolution to `Option 4 (1344x768)` or `Option 2 (540p)` during creative tests, set <b>Master Output Resolution</b> to `1920x1080` (`Lanczos` + `0.25` Sharpen), and set `Batch Queue Auto-Stitch Mode` to `Fast Preview During Queue` for snappy feedback.",
            "<b>Maximum Quality Path:</b> Use `540p` or `768p` + `FlashVSR+ Turbo x2` / `SeedVR2 x2` spatial upsampling (or native `1088p` + `1x H3 Face Refiner`) so detail is synthesized rather than simply interpolated."
          ]
        }
      ],
      jumpTab: "settings",
      jumpLabel: "Open Project & Models"
    },

    "tab-console": {
      group: "Workspace Tabs",
      icon: "🚀",
      title: "Render Queue & Live Logs Tab (Stage 2)",
      summary:
        "Hash-driven multi-engine job queue supporting simultaneous Local GPU, `fal.ai`, and `MiniMax` execution lanes, drag reordering, inline overrides, and raw SSE console logs.",
      workflowRole: "<b>Workflow Role (Step 6):</b> Queue out-of-date Stage 1/2 jobs, balance local VRAM vs. cloud concurrency, and track ETA/costs live.",
      figure: {
        src: "help_img/tab_console.png",
        caption: "Render Console — Multi-Engine Toggles, Parallel Spinners, Hash Queue & Interactive Controls",
        legend: [
          { num: 1, label: "▶ Run / ⏹ Stop All Toggle", desc: "Starts processing queued passes for all ticked engines (toggles to Stop All mid-run for safe cancellation)." },
          { num: 2, label: "Engine Checkboxes & Concurrency", desc: "Enable 🖥️ Local (N), ☁️ fal.ai × 1–40, and 🎥 MiniMax × 1–30 simultaneously (unticking drains active job cleanly). Dev ?dev=1 reveals 🧪 Dummy Mode." },
          { num: 3, label: "Queue vs. Live Logs View", desc: "Toggle between interactive queue table and 📜 Live Logs raw Wan2GP / API / FFmpeg SSE terminal." },
          { num: 4, label: "Active Status & Cloud Spend Card", desc: "Displays active multi-engine lanes, Window X/Y steps, calibrated total remaining ETA, and ~USD cloud estimate." },
          { num: 5, label: "Filters, Sort & Hash Scan", desc: "Switch Pending / Done / All, sort by Scene Order / Engine / Length (click again to reverse), ➕ Queue Missing / Changed, or 🧹 Clear." },
          { num: 6, label: "Queue Row Workflows", desc: "Drag ⠿ handles to reorder (Two-Pass P1+P2 stay coupled!), switch per-row Engine override inline, inspect Reason/Est, or Retry/⬆️/⬇️/🗑️." }
        ]
      },
      cards: [
        {
          title: "Smart Queue Mechanics You Can Rely On",
          bullets: [
            "<b>Automatic Change Detection:</b> `➕ Queue Missing / Changed` hashes anchors, prompts, seeds, timing pads, filters, and stems — untouched scenes stay cleanly in `Up-to-Date`.",
            "<b>Mid-Run Enqueue &amp; Recovery:</b> Queuing a new pass or scene while another engine is already running wakes idle engines immediately. If Local GPU hits CUDA OOM, Studio resets once and retries automatically.",
            "<b>Coupled Duets &amp; Pass-1 Sync:</b> Queueing or moving Pass 1 of a Two-Pass Duet automatically keeps Pass 2 scheduled behind it so Pass 2 never renders against a stale Pass 1."
          ]
        }
      ],
      jumpTab: "console",
      jumpLabel: "Open Render Queue"
    },

    "tab-master": {
      group: "Workspace Tabs",
      icon: "📺",
      title: "Master Video Tab (Stage 3)",
      summary:
        "Plays the song-synced stitched master MP4 alongside live Two-Pass overlay guides, scene loop focus, resolution/scale telemetry, and immediate re-stitch controls.",
      workflowRole: "<b>Workflow Role (Step 7):</b> Preview full-video rhythm with anchor placeholders early, loop specific cuts during polish, and render the release MP4.",
      figure: {
        src: "help_img/tab_master.png",
        caption: "Master Video Player — Loop Pill, Scale Telemetry, Interactive Split Guides & Stitch Worker",
        legend: [
          { num: 1, label: "Status, Scale & Active Loop Badges", desc: "Shows Available/Stitching %, Native → Master scale formula (e.g. Lanczos + Sharpen or 1088→1080 1:1 Center Crop), and active 🔁 Loop." },
          { num: 2, label: "Master Res Quick Override", desc: "Switch output target (Match Render up to 4K UHD) without switching back to Settings; click 🧵 Stitch to rebuild." },
          { num: 3, label: "📐 Guides: On/Off & 🔄 Reload", desc: "Draws interactive Split X line and draggable Pass 2 ROI boxes directly atop Two-Pass Duet playback." },
          { num: 4, label: "🧵 Stitch Master Video", desc: "Auto-saves unsaved JSON, safely unloads Windows file locks from the player, shows live % stitch progress, and reloads the new MP4." },
          { num: 5, label: "Synced Video & Anchor Placeholders", desc: "Plays rendered MP4s seamlessly across unrendered scenes (shown as timed Stage 1 anchor placeholders) locked to master audio." }
        ]
      },
      cards: [
        {
          title: "Review & Delivery Workflows",
          bullets: [
            "<b>Staging Rough-Cut Pacing:</b> Even with zero scenes rendered yet, click <b>🧵 Stitch Master Video</b> to generate a timed animatic of all your Stage 1 Anchors synced to the song — verify every cut beat before spending GPU hours!",
            "<b>Focused Cut Inspection (`↻ Repeat`):</b> Click `↻` on the Timeline Minimap, Scene block, or <b>📋 Scenes</b> card to jump here and continuously loop just that scene while watching lip-sync, lighting continuity, and Split X placement.",
            "<b>Sharp 1080p Pixel-1:1 Tip:</b> If rendering natively at `1920x1088` and stitching to `1920x1080`, Studio uses an exact 8px center vertical crop with zero blur instead of resampling."
          ]
        }
      ],
      jumpTab: "master",
      jumpLabel: "Open Master Video"
    }
  };

  window.MVG_HELP_WORKFLOW_STEPS = WORKFLOW_STEPS;
  window.MVG_HELP_TOPICS = Object.assign(window.MVG_HELP_TOPICS || {}, TOPICS);
})();
