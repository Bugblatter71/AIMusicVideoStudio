---
name: mvg-queue-and-wan2gp
description: Studio UI queue submission, anchor/scene queuing rules, non-blocking rendering policy, queue diagnostics, multi-engine scheduling (Local GPU / fal.ai / MiniMax), Wan2GP integration rules, CUDA OOM auto-retry, state hashes validation, and cancellation recovery.
---

# MVG Queue Engine & Wan2GP Integration

Use this skill whenever submitting anchors or scenes to render, modifying queued project state, debugging render queue states, inspecting `failed` / `CUDA OOM` items, validating `model_profiles.json`, or tracing cancellation recovery.

---

## 0. Agent Studio-First Queuing & Non-Blocking Rules (CRITICAL)

> [!IMPORTANT]
> **Never** launch live GPU renders directly via CLI `python work/run_overnight_v3.py ...` inside `run_command`, **never** edit `v3_queue.json` directly while Studio is running, and **never** set `schedule` timers or polling loops to wait for renders. Direct CLI runs block chat turns, bypass `v3_queue.json`, and hide regenerated anchors from the Studio **Queue** list.

1. **Always Use the Live Studio UI HTTP API (`http://127.0.0.1:7860`, `BypassSandbox: true`, `<1s` return)** via `.agents/skills/mvg-queue-and-wan2gp/scripts/studio_api.py` (prefer this repo script over `python -c` or `Invoke-RestMethod` so prefix-based permission grants match without prompting):
   ```bash
   python .agents/skills/mvg-queue-and-wan2gp/scripts/studio_api.py status
   python .agents/skills/mvg-queue-and-wan2gp/scripts/studio_api.py queue <slug> --queued-only
   python .agents/skills/mvg-queue-and-wan2gp/scripts/studio_api.py put-project <slug> [file.json]
   python .agents/skills/mvg-queue-and-wan2gp/scripts/studio_api.py start <slug> [args...]
   python .agents/skills/mvg-queue-and-wan2gp/scripts/studio_api.py reorder <slug> <id> <target_id> before
   python .agents/skills/mvg-queue-and-wan2gp/scripts/studio_api.py activate-take <slug> <scene_id> <take_id>
   ```
   - **Check status / queue (read-only)**:
     - `GET /api/render/status`
     - `GET /api/project/<slug>/queue` (returns `queue` and `done_queue`)
   - **Save project JSON edits safely**:
     - `PUT /api/project/<slug>` with the full updated project JSON (takes a backup, locks queue/state files, recomputes hashes + Done history, and wakes an active worker cleanly).
   - **Queue anchors (visible in both Queue & Done lists)**:
     - Put desired seed/prompt/renderer on `anchors[i]` first (`PUT /api/project/<slug>`), then send:
       `POST /api/render/start` with `{"slug": "<slug>", "args": ["--anchors-only", "A28", "A29"]}`
     - Pass anchor IDs (`"A28"`, `"ALL"`) or multi-take counts (`"A28:x3"`). Use `":s<seed>"` only when forcing a one-off seed override; put normal seeds directly in `anchors[i].seed`.
   - **Start or target scene renders**:
     - `POST /api/render/start` with `{"slug": "<slug>"}` (starts all pending queue items) or `{"slug": "<slug>", "args": ["S13"]}` (single scene) or `{"slug": "<slug>", "args": ["stitch"]}` (`POST /api/stitch` also triggers restitching).
   - **Curate queue items cleanly**:
     - `POST /api/queue/enqueue`, `POST /api/queue/reorder`, `POST /api/queue/move`, `POST /api/queue/remove`, `POST /api/render/stop`.
2. **Avoid Re-Queuing Verified-Clean Scenes on Shared `@character` / Global Negative Edits**:
   - Editing a shared `@character` look or `video_shared_settings.negative_prompt` changes task hashes for **every** scene referencing it. When you only want specific scenes re-rendered, scope edits to those scenes (e.g., per-scene `negative_prompt` / look clone) or selectively sync `state_hashes.json` for already-verified clean renders before queuing.
3. **CLI Only When Offline**: Only use `python work/run_overnight_v3.py` in a terminal for offline commands (`--list`, `--sync-hashes`, `stitch`, `import-clip`), `--dummy` tests, or when Studio UI (`127.0.0.1:7860`) is stopped and the user asks for an offline batch run.

---

## 1. Fast Diagnostics (`diagnose_queue_state.py`)

Reads `work/jobs` and per-backend `engine_status_{local,fal,minimax}*.json` files:

```bash
python .agents/skills/mvg-queue-and-wan2gp/scripts/diagnose_queue_state.py <slug>
python .agents/skills/mvg-queue-and-wan2gp/scripts/diagnose_queue_state.py <slug> --json
```

---

## 2. Queue Evaluation & Scheduling Rules

`work/ui/server_queue.py` + `work/pipeline/stage2_hashes.py` evaluate each pass in priority order:

1. **Active Render**: Matching pass running in any backend slot (`local`, `fal`, `minimax`) stays `rendering`.
2. **User Curation**: `FORCED` / `TARGETED` queued items and unchanged `failed` items (`status == "failed"`) remain preserved across soft queue refreshes so failed items stay visible in the **Pending** filter (`queued || rendering || failed`) with their failure reason (`CUDA OOM` / `FAILED (code N)`) and tooltip error.
3. **Missing File / Two-Pass Dependency**: Missing MP4 (`>50 KB`) or Pass 1 dirty/newer triggers `queued` (`PASS 2` compares `takes_manifest` `created_at` & `parent_p1_task_hash` to avoid false requeues).
4. **Timeline Coverage & Anchors / Refs**: Timeline exceeding `render_start..render_end` -> `TIMELINE CHANGED`; anchor SHA-256 / mtime changes (with vault `anchor_sha256` equality check) -> `ANCHOR <ID> EDITED`; ref images newer -> `REF ... NEWER ON DISK`.
5. **Hash Diff + Vault Auto-Promotion**: `try_auto_promote_vault_hit` promotes matching historical takes in `<50ms` (`UP-TO-DATE (VAULT HIT)`); otherwise marked `queued`.

### Multi-Engine Execution & OOM Recovery
- `enabled_engines` defaults safely to `{"local": True, "fal": False, "minimax": False}` so cloud spending never triggers unintentionally.
- When **▶ Run** starts, `requeue_failed_items` resets failed items on currently enabled engines back to `queued`.
- Local CUDA OOM crashes trigger `execute_slot_task_with_oom_retry` (`local_oom_retries = 1`) in a fresh subprocess, resetting `started_at` on retry; if retry still fails, `read_task_failure_summary` captures `"CUDA OOM"` and error text on the queue item and pauses only that engine.
- `is_status_valid_for_slot` allows up to `14400s` (4h) between step updates on heavy local renders so `1920x1088` denoising doesn't silently expire.

---

## 3. Cancellation & Unlinked Clip Recovery

Before Stage 2 overwrites a clip, `before_scene_render` hardlinks the old take in `takes/` and unlinks the working file. On cancellation (`cancel_request.json`) or non-zero exit, `_restore_if_unlinked` / `restore_previous_active_take_if_missing` restores the prior active take so no slot vanishes from disk.

---

## 4. Validate Model Profiles (`validate_wgp_profile.py`)

```bash
python .agents/skills/mvg-queue-and-wan2gp/scripts/validate_wgp_profile.py
```

Verifies multiple-of-16 resolutions (`video_resolutions`), required fields across `anchor_renderers` / `video_renderers`, and cross-checks cloud sections against `fal_catalog.py`.

---

## 5. Offline Wan2GP Render Forensics & Validation

When diagnosing glitchy, mismatched, or seaming takes without touching the live GPU:

1. **Inspect Embedded MP4 Render Settings (`read_embedded_render_settings` in `work/pipeline/media_utils.py`)**:
   Wan2GP writes the actual task parameters into each rendered MP4's `format_tags.comment` JSON (`model_type`, `video_prompt_type`, `denoising_strength`, `masking_strength`, `guidance_phases`, `num_inference_steps`). Check this first to confirm which model profile and mask mode produced a clip.
2. **Verify Spatial Seam & Mask Coordinates Quantitatively**:
   - Inspect raw grayscale values of `work/jobs/.../mask_*.mp4` at `round(split_x * width)` to confirm the exact hard mask boundary.
   - Compare Pass 1 vs. Pass 2 frames at identical timestamps across horizontal `x`-buckets; a ramp across `~10%` of frame width (`~180px` at `1920px`) left of `split_x` is characteristic of LTX-2 `MVGA`'s `_apply_ltx2_mask_blend` (`LTX2_INPAINTING_LAPLACIAN_MASK_LOW_RES_DILATION = 6` at `long_side = 64`), combined with `#66FF00` erasure of masked guide frames after Frame 0.
3. **CPU-Only `wgp.validate_task` Probing (`BypassSandbox: true`, zero GPU inference)**:
   To test candidate `video_prompt_type` / `masking_strength` / `denoising_strength` combinations before editing `model_profiles.json`, run Wan2GP's Python (`BypassSandbox: true`) against `wgp.validate_task` and verify installed LoRA weights in Wan2GP's `loras/` directory (e.g., whether an `in-outpainting` or `union-control` IC-LoRA actually exists on disk).

---

## 6. Batch Auto-Critique Wake Loop (VS Code Session)

1. **Arm the session once** (`BypassSandbox: true`; re-run after any VS Code restart if Studio reports `Needs Re-arm`):
   ```bash
   python .agents/skills/mvg-queue-and-wan2gp/scripts/studio_api.py arm-wake <slug>
   ```
   The user enables/disables waking directly from the Studio UI **🤖 Auto-Critique Wake** toggle (and adjusts per-project retry caps `project.auto_critique.max_scene_retries` / `max_anchor_retries`, defaulting to `2` scenes / `3` anchors, under **Project Settings**).
2. **Never poll on a timer** — end your turn and wait for Studio's `MVG_BATCH_QA_WAKE` message after a local batch + Tier 1 VLM drain completes.
3. **When woken by `MVG_BATCH_QA_WAKE`**:
   - Inspect every newly finished local `take_id` via `read_file` on its dense timestamped strip (`strip_path` in `work/critique/_review_strips/`) and directly on `clip_path` `.mp4` whenever motion, lip-sync, continuity, or prompt fidelity is uncertain.
   - **Auto-promote passing takes**: run `studio_api.py activate-take <slug> <scene_id> <take_id>` (previous takes remain preserved in `work/renders/takes/` for rollback).
   - **Strict Local-Only Rule**: skip any scene resolved to `fal`/`minimax`, skip any `external` or cloud-backend anchor, and never auto-regenerate a local anchor shared by a cloud scene.
   - **Bounded Retries**: respect `retries_used < retry_limit`, vary `seed`/prompt (so Vault hash hits never silently no-op), run local anchor fixes (`--anchors-only <AID>`) before dependent scenes when anchor issues occur, submit via `put-project` + `start <slug>` (local only), call `studio_api.py mark-reviewed`, and end your turn cleanly.
