"""Orchestration for intra-scene sub-chunks and inter-scene seamless continuation."""

from __future__ import annotations

import copy
import json
import subprocess
import time
from pathlib import Path
from typing import Any

from .media_utils import (
    _file_sha256,
    _sha256,
    probe_video_duration,
    probe_video_frames,
    render_settings_of,
    resolve_rendered_clip_path,
)
from .project_paths import (
    relativize_project_path,
    relativize_task_paths,
    resolve_manifest_active_take_clip,
)
from .prompts import compile_modular_scene_prompt, extract_anchor_id, resolve_marker_prompt
from .seam_normalize import (
    apply_scene_color_discipline, extract_lossless_tail,
    normalize_seam_settings,
    resolve_chunk_anchors,
    stitch_seamless_chunks,
    strip_overlap_with_pin,
)
from .seam_pipeline import (
    ChunkNormPipeline,
    chunk_paths as _chunk_paths,
    collect_scene_chunk_anchor_paths as _collect_chunk_anchor_paths,
    compute_chunk_render_hash as _compute_chunk_render_hash,
    compute_chunk_step_params as _compute_chunk_step_params,
    gen_chunk_strip as _gen_chunk_strip,
    is_previous_chain_run_complete as _is_prev_chain_complete,
    mark_chunk_state_flag as _mark_chunk_state_flag,
)
from .takes import (
    after_scene_render,
    before_scene_render,
    restore_previous_active_take_if_missing,
)
from .wgp_bridge import (
    check_cancel_requested,
    clear_cancel_request,
    execute_wgp_job,
    resolve_session_for_backend,
    write_engine_status,
)

_TWO_PASS_MODES = {"duet", "duet_method_b", "two_pass_gva", "gva_male_left_silent_right"}


def supports_video_continuation(rspec: dict | None, sc: dict | None = None, backend: str = "local") -> tuple[bool, str]:
    """Checks whether renderer + scene mode + backend supports native Wan2GP `video_source` continuation."""
    bk = str(backend or "local").strip().lower()
    if bk in ("fal", "minimax"):
        return False, "Cloud backends (fal.ai / MiniMax API) do not support frame-exact video_source tails; use Local GPU."
    if sc is not None and str(sc.get("mode") or "solo").strip().lower() in _TWO_PASS_MODES:
        return False, "Two-Pass Duet scenes already run Pass 2 inpainting; switch to Solo or Stereo Duet for chaining."
    spec = rspec or {}
    mtype = str(spec.get("model_type") or "").lower()
    rmode = str(spec.get("ref_mode") or "").lower()
    if rmode == "ltx2_msr" or "msr" in mtype:
        return False, "LTX-2.5 MSR (#19) is single-window only (sliding_window=false) and cannot continue from video_source."
    if any(k in mtype for k in ("minimax_h3", "ltx2", "i2v", "wan")):
        return True, ""
    return False, f"Model '{mtype}' does not advertise video_source history continuation."


def resolve_overlap_frames(rspec: dict | None, seam_settings: dict | None = None) -> int:
    """Returns model-compatible overlap frame count (`1+17n` H3, `1+8n` LTX-2, or `1` for Wan 2.2 / 1-frame models)."""
    spec = rspec or {}
    mtype = str(spec.get("model_type") or "").lower()
    spec_ov = spec.get("sliding_window_overlap")
    cfg = normalize_seam_settings(seam_settings)
    req = int(cfg["overlap_frames"])
    if "minimax_h3" in mtype or "h3" in mtype:
        valid = (18, 35, 52)
        return 18 if req <= 0 else min(valid, key=lambda v: abs(v - req))
    if "ltx2" in mtype:
        valid = (9, 17, 25, 33)
        return 9 if req <= 0 else min(valid, key=lambda v: abs(v - req))
    if (spec_ov is not None and int(spec_ov) == 1) or any(k in mtype for k in ("i2v_2_2", "ti2v_2_2", "_2_2", "wan_5b")):
        return 1
    valid_w = (9, 17, 25)
    return 9 if req <= 0 else min(valid_w, key=lambda v: abs(v - req))


def resolve_upstream_scene(ctx: Any, sc: dict) -> dict | None:
    """Resolves `sc['continue_from']` (`'prev'` or explicit scene ID) to a prior scene dict."""
    cf = str(sc.get("continue_from") or "").strip()
    if not cf or cf.lower() in ("none", "off", "false", "null"):
        return None
    scenes = getattr(ctx, "scenes", None) or []
    sid = str(sc.get("id") or "").strip().upper()
    if cf.lower() in ("prev", "previous", "auto"):
        idx = next((i for i, s in enumerate(scenes) if str(s.get("id") or "").strip().upper() == sid), -1)
        return scenes[idx - 1] if idx > 0 else None
    cf_u = cf.upper()
    return next((s for s in scenes if str(s.get("id") or "").strip().upper() == cf_u and str(s.get("id") or "").strip().upper() != sid), None)


def _scene_canonical_clip(ctx: Any, sc: dict) -> tuple[str, Path | None]:
    from .upscale import resolve_scene_canonical_stem

    _, vrspec = ctx.resolve_video_renderer(sc)
    res_str = ctx.resolve_scene_resolution(sc, vrspec)
    stem, _, _ = resolve_scene_canonical_stem(sc, ctx.renders_dir, res_str)
    act_clip, _ = resolve_manifest_active_take_clip(ctx.project_dir, sc["id"], ctx.renders_dir)
    if act_clip and act_clip.is_file() and act_clip.stat().st_size > 1000:
        return stem, act_clip
    cand = resolve_rendered_clip_path(ctx.renders_dir, stem, promote=True)
    return (stem, cand) if cand.is_file() else (stem, None)


def _upstream_timeline_end_frame(ctx: Any, upstream_sc: dict) -> int | None:
    """Returns exact frame index where Stage 3 trims unchunked `upstream_sc` (or None when chunked/tail-padded)."""
    if upstream_sc.get("chunks"):
        return None
    h_pad, t_pad = ctx.get_scene_render_padding(upstream_sc) if hasattr(ctx, "get_scene_render_padding") else (0.0, 0.0)
    if t_pad > 0.001:
        return None
    fps_u = float(getattr(ctx, "fps", 24) or 24)
    tgt_f = max(1, int(round(float(upstream_sc.get("end", 0)) * fps_u)) - int(round(float(upstream_sc.get("start", 0)) * fps_u)))
    head_f = int(round((h_pad + float(getattr(ctx, "trim_first_frame_s", 0.0) or 0.0)) * fps_u))
    return head_f + tgt_f


def resolve_upstream_clip_and_tail(ctx: Any, upstream_sc: dict, overlap_frames: int) -> tuple[Path | None, Path | None]:
    """Finds `upstream_sc` active clip and extracts/caches its lossless `overlap_frames` tail at timeline cut."""
    stem, up_clip = _scene_canonical_clip(ctx, upstream_sc)
    if up_clip is None or not up_clip.is_file():
        return None, None
    max_end_f = _upstream_timeline_end_frame(ctx, upstream_sc)
    tail_path = ctx.renders_dir / "tails" / f"{stem}_ov{int(overlap_frames)}_tail.mp4"
    needs_extract = (
        not tail_path.is_file()
        or tail_path.stat().st_size < 500
        or tail_path.stat().st_mtime < up_clip.stat().st_mtime
        or int(probe_video_frames(ctx.ffmpeg, tail_path) or 0) != int(overlap_frames)
    )
    if needs_extract:
        extracted = extract_lossless_tail(ctx.ffmpeg, up_clip, int(overlap_frames), tail_path, max_end_frame=max_end_f)
        return up_clip, extracted
    return up_clip, tail_path


def configure_continuation_task(task: dict, video_source: Path, overlap_frames: int, has_end: bool = False) -> dict:
    """Switches a video task to Wan2GP `video_source` continuation (1-frame overlap -> last-frame `image_start`)."""
    from .continuation_frame import apply_single_frame_continuation
    if int(overlap_frames) <= 1 and apply_single_frame_continuation(task, video_source, has_end):
        return task
    task.pop("image_start", None)
    task["image_prompt_type"] = "VE" if (has_end and task.get("image_end")) else "V"
    task["video_source"] = str(video_source)
    task["sliding_window_overlap"] = int(overlap_frames)
    return task


def compute_scene_chain_hash_extras(ctx: Any, sc: dict, vrspec: dict | None = None) -> dict | None:
    """Returns hash-relevant chain metadata (`None` when scene uses neither `continue_from` nor `chunks`)."""
    cf_raw = str(sc.get("continue_from") or "").strip()
    chunks = sc.get("chunks") if isinstance(sc.get("chunks"), list) else []
    if (not cf_raw or cf_raw.lower() in ("none", "off", "false", "null")) and not chunks:
        return None

    extra: dict[str, Any] = {}
    spec = vrspec or ctx.resolve_video_renderer(sc)[1]
    ov = resolve_overlap_frames(spec, sc.get("seam_settings"))
    extra["chain_ov"] = ov

    up_sc = resolve_upstream_scene(ctx, sc)
    if up_sc is not None:
        stem, up_clip = _scene_canonical_clip(ctx, up_sc)
        end_f = _upstream_timeline_end_frame(ctx, up_sc)
        sfx = f":{end_f}" if end_f else ""
        extra["continue_from"] = up_sc["id"]
        extra["upstream_sig"] = f"{_file_sha256(up_clip)}{sfx}" if up_clip and up_clip.is_file() else f"missing:{stem}{sfx}"

    if chunks:
        from .video_guides import video_guide_hash_payload
        extra["chunks"] = [
            {
                "id": str(c.get("id") or f"c{i:02d}"),
                "s": round(float(c.get("start_offset", 0.0)), 3), "e": round(float(c.get("end_offset", 0.0)), 3),
                "p": str(c.get("prompt") or ""), "seed": c.get("seed"),
                **({"a": str(c["anchor"])} if str(c.get("anchor") or "").strip() else {}),
                **({"ae": str(c["anchor_end"])} if str(c.get("anchor_end") or "").strip() else {}),
                **({"st": str(c["stem"])} if str(c.get("stem") or "").strip() else {}),
                **({"ir": c["image_refs"]} if c.get("image_refs") else {}),
                **({"vg": vg} if (vg := video_guide_hash_payload(ctx.project_dir, spec, sc=sc, ch=c)) else {}),
            }
            for i, c in enumerate(chunks, 1) if isinstance(c, dict)
        ]
    return extra


def build_subdivided_chunks(sc: dict, count_or_dur: float | int, by_duration: bool = False) -> list[dict]:
    """Generates contiguous sub-chunks partitioning `[0, sc.end - sc.start]`."""
    dur = max(0.5, float(sc.get("end", 0.0)) - float(sc.get("start", 0.0)))
    if by_duration:
        step = max(1.0, float(count_or_dur or 5.0))
        bounds = []
        cur = 0.0
        while cur < dur - 0.15:
            nxt = min(dur, round(cur + step, 2))
            if dur - nxt < 0.75:
                nxt = round(dur, 2)
            bounds.append((round(cur, 2), nxt))
            cur = nxt
    else:
        n = max(1, min(20, int(count_or_dur or 2)))
        step = dur / n
        bounds = [(round(i * step, 2), round(dur if i == n - 1 else (i + 1) * step, 2)) for i in range(n)]
    return [
        {"id": f"c{i:02d}", "start_offset": s, "end_offset": e, "prompt": "", "seed": None}
        for i, (s, e) in enumerate(bounds, 1)
    ]


def _stem_for_scene(sc: dict) -> tuple[str, str]:
    mode = str(sc.get("mode") or "solo").lower()
    if mode in ("duet_method_a", "duet_a"):
        return (sc.get("stem_m") or sc.get("stem_left") or "male"), (sc.get("stem_f") or sc.get("stem_right") or "female")
    if mode in ("silent_locked", "silent", "ambient"):
        return "silent", ""
    return (sc.get("stem") or ("female" if mode == "female_solo" else "male")), ""


def render_scene_chunks(
    ctx: Any, lazy_session: Any, sc: dict, out_name: str, out_mp4: Path, t_parent: dict, t_hash: str, state: dict,
    idx: int, total_tasks: int, reason: str, dummy_render: bool = False, queue_item: dict | None = None, sync_queue_fn=None,
) -> tuple[float, float, dict | None]:
    """Executes incremental intra-scene chunk chain (`c01..cN`) and stitches active `out_mp4`."""
    sid = sc["id"]
    vrspec = ctx.resolve_video_renderer(sc)[1]
    fps = float(ctx.model_fps(vrspec))
    res_str = t_parent.get("resolution") or ctx.resolve_scene_resolution(sc, vrspec)
    chunks = [dict(c) for c in (sc.get("chunks") or []) if isinstance(c, dict)]
    if not chunks:
        raise ValueError(f"Scene {sid} has no valid chunks.")

    task_backend = str(t_parent.get("_backend") or t_parent.get("backend") or getattr(ctx, "cli_backend", "") or "local").strip().lower()
    ok_cont, err_cont = supports_video_continuation(vrspec, sc=sc, backend=task_backend)
    if not ok_cont:
        raise RuntimeError(err_cont)

    seam_cfg = normalize_seam_settings(sc.get("seam_settings"))
    overlap_frames = resolve_overlap_frames(vrspec, seam_cfg)
    overlap_sec = overlap_frames / fps

    head_pad, tail_pad = ctx.get_scene_render_padding(sc)
    sc_start = float(sc["start"])
    base_seed = int(sc.get("seed") if sc.get("seed") is not None else 1000)
    aid_start, anchor_start = ctx.resolve_anchor_path(sc["anchor"])
    _, anchor_end = ctx.resolve_anchor_path(sc["anchor_end"]) if sc.get("anchor_end") else ("", None)
    up_sc = resolve_upstream_scene(ctx, sc)
    _, upstream_tail = resolve_upstream_clip_and_tail(ctx, up_sc, overlap_frames) if up_sc else (None, None)

    cdir = ctx.renders_dir / "chunks" / sid
    cdir.mkdir(parents=True, exist_ok=True)
    cstate_file = cdir / "chunk_state.json"
    cstate: dict[str, Any] = {}
    if cstate_file.is_file():
        try:
            cstate = json.loads(cstate_file.read_text(encoding="utf-8"))
        except Exception:
            cstate = {}

    from_cid = str(getattr(ctx, "start_chunk_id", "") or "").strip().upper()
    force_downstream = False
    chunk_mp4s: list[Path] = []
    t_overall_start = time.time()
    stem_a, stem_b = _stem_for_scene(sc)
    raw_base_prompt = compile_modular_scene_prompt(sc, pass_num=None)
    out_existed_before = out_mp4.is_file() and out_mp4.stat().st_size > 1000
    force_all_chunks = bool(
        from_cid == "" and reason.strip().upper() == "FORCED"
        and _is_prev_chain_complete(cstate, chunks, t_hash, out_existed_before, ctx, sid, out_name)
    )

    before_scene_render(ctx, sc, out_name, out_mp4, state)
    norm_pipe = ChunkNormPipeline(ctx.ffmpeg, cdir, seam_settings=seam_cfg)
    try:
        session = None if dummy_render else resolve_session_for_backend(lazy_session, task_backend)

        prev_tail: Path | None = upstream_tail
        cut_indices: set[int] = set()
        for c_idx, ch in enumerate(chunks, 1):
            cid = str(ch.get("id") or f"c{c_idx:02d}")
            if from_cid and cid.upper() == from_cid:
                force_downstream = True

            cp = _chunk_paths(ctx, sid, out_name, cid)
            has_prev_tail = bool(prev_tail is not None and prev_tail.is_file())
            prm = _compute_chunk_step_params(
                ctx, sc, ch, c_idx, len(chunks), vrspec, fps, head_pad, tail_pad, sc_start,
                base_seed, stem_a, stem_b, raw_base_prompt, anchor_start, anchor_end,
                overlap_frames, has_prev_tail,
            )
            is_last, ch_start, ch_end = prm["is_last"], prm["ch_start"], prm["ch_end"]
            force_cut, use_cont = prm["force_cut"], prm["use_cont"]
            if force_cut and c_idx > 1:
                cut_indices.add(c_idx)
            target_chunk_frames, c_new_dur = prm["target_frames"], prm["dur"]
            eff_ov, v_frames, gen_dur, audio_s = prm["eff_ov"], prm["v_frames"], prm["gen_dur"], prm["audio_s"]
            c_prompt_raw, c_prompt, c_seed, c_refs = prm["c_prompt_raw"], prm["c_prompt"], prm["c_seed"], prm["c_refs"]
            eff_a, eff_b = prm["eff_a"], prm["eff_b"]
            up_tail_hash = _file_sha256(prev_tail) if use_cont else (f"anchor:{_file_sha256(ch_start)}" if ch_start.is_file() else "none")
            ch_hash = _compute_chunk_render_hash(
                ctx, sc, ch, vrspec, res_str, t_parent.get("model_type"),
                c_prompt_raw, c_prompt, c_seed, c_refs, ch_start, ch_end,
                v_frames, target_chunk_frames, eff_ov, up_tail_hash,
                eff_a, eff_b, audio_s, gen_dur, task_backend,
            )
            stored_entry = (cstate.get("chunks") or {}).get(cid) or {}
            can_reuse = (
                not force_downstream
                and not force_all_chunks
                and stored_entry.get("hash") == ch_hash
                and cp["mp4"].is_file() and cp["mp4"].stat().st_size > 1000
                and (is_last or (cp["tail"].is_file() and cp["tail"].stat().st_size > 500))
            )

            if can_reuse:
                print(f"      [{sid} {cid} ({c_idx}/{len(chunks)})] UP-TO-DATE — skipping.", flush=True)
                chunk_mp4s.append(cp["mp4"])
                norm_pipe.enqueue(c_idx, cp["mp4"], is_cut=(c_idx in cut_indices))
                if not is_last:
                    t_cur = cp["tail"] if cp["tail"].is_file() else None
                    t_ok = bool(t_cur and int(probe_video_frames(ctx.ffmpeg, t_cur) or 0) == int(overlap_frames))
                    prev_tail = t_cur if t_ok else extract_lossless_tail(ctx.ffmpeg, cp["mp4"], overlap_frames, cp["tail"])
                else:
                    prev_tail = None
                continue

            force_downstream = True
            _mark_chunk_state_flag(cstate, cstate_file, in_progress=True)
            wav_path = ctx.resolve_scene_stereo_audio(f"{sid}_{cid}", eff_a, eff_b, audio_s, gen_dur, v_frames) if eff_b else ctx.resolve_scene_audio(f"{sid}_{cid}", eff_a, audio_s, gen_dur, v_frames)

            c_task = ctx.make_video_task(
                output_filename=f"{out_name}__{cid}",
                prompt=c_prompt,
                video_length=v_frames,
                seed=c_seed,
                image_start=ch_start,
                audio_path=wav_path,
                rspec=vrspec,
                image_refs=c_refs,
                image_end=ch_end,
                sc=sc,
                ch=ch,
                pass_num=None,
                video_source=(prev_tail if use_cont else None),
                overlap_frames=(eff_ov if use_cont else None),
            )
            exec_task = {k: v for k, v in c_task.items() if k not in ("render_start", "render_end") and not k.startswith("_")}
            chunk_reason = f"{reason} ({cid} {c_idx}/{len(chunks)})"
            if isinstance(queue_item, dict):
                queue_item["reason"] = chunk_reason
                queue_item["active_chunk"] = {"chunk_id": cid, "chunk_index": c_idx, "chunk_total": len(chunks)}
                queue_item["pct"] = 0.0
                queue_item["step"] = 0
                if sync_queue_fn is not None:
                    sync_queue_fn()
            write_engine_status(ctx, {"state": "rendering", "phase": "starting", "raw_phase": f"Starting {cid.upper()}...", "pct": 0.0, "step": None, "total_steps": None, "chunk_id": cid, "chunk_index": c_idx, "chunk_total": len(chunks), "reason": chunk_reason, "filename": f"{out_name}.mp4", "output_filename": out_name}, backend=task_backend, task_stem=out_name)
            print(
                f"[CHUNKS_UPDATED] {json.dumps({'slug': ctx.project_dir.name, 'scene_id': sid, 'chunk_id': cid, 'state': 'rendering', 'chunk_index': c_idx, 'chunk_total': len(chunks)})}",
                flush=True,
            )
            print(
                f"      [{sid} {cid} ({c_idx}/{len(chunks)})] Rendering {c_new_dur:.2f}s"
                + (f" (continue ov={eff_ov}f from tail)" if use_cont else " (from start anchor)")
                + "...",
                flush=True,
            )

            if dummy_render:
                d_dur = v_frames / fps
                w_px, h_px = [int(x) for x in res_str.split("x")]
                cmd = [
                    str(ctx.ffmpeg), "-y", "-f", "lavfi",
                    "-i", f"testsrc2=size={w_px}x{h_px}:rate={fps}:d={d_dur:.3f}",
                    "-vf", f"drawtext=text='[{sid}-{cid}]':fontcolor=white:fontsize=24:x=(w-text_w)/2:y=(h-text_h)/2",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-t", f"{d_dur:.3f}",
                    str(cp["raw"]),
                ]
                subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                res, was_cancelled, _ = execute_wgp_job(
                    ctx=ctx, session=session, task_cfg=exec_task, idx=idx, total=total_tasks,
                    filename=f"{out_name}.mp4", stage="scene", reason=chunk_reason,
                    model=str(c_task.get("model_type") or ""), frames=v_frames, resolution=res_str,
                    on_progress_item=queue_item, sync_queue_fn=sync_queue_fn,
                )
                if was_cancelled:
                    clear_cancel_request(ctx, backend=task_backend, task_stem=out_name, include_global=True)
                    write_engine_status(ctx, {"state": "cancelled", "phase": "cancelled", "raw_phase": "Stopped by user"}, backend=task_backend, task_stem=out_name)
                    raise RuntimeError(f"Cancelled rendering {out_mp4.name} ({cid})")
                if not res.success or not res.generated_files:
                    err_list = [e.message for e in (res.errors or [])]
                    write_engine_status(ctx, {"state": "failed", "phase": "failed", "error": err_list}, backend=task_backend, task_stem=out_name)
                    raise RuntimeError(f"Failed rendering {out_mp4.name} ({cid}): {err_list}")
                Path(res.generated_files[0]).replace(cp["raw"])

            strip_overlap_with_pin(
                ctx.ffmpeg, cp["raw"], eff_ov, cp["mp4"],
                ref_tail_clip=(prev_tail if use_cont else None),
                max_frames=target_chunk_frames,
                keep_audio=False,
            )
            cp["raw"].unlink(missing_ok=True)
            prev_tail = extract_lossless_tail(ctx.ffmpeg, cp["mp4"], overlap_frames, cp["tail"])
            _gen_chunk_strip(ctx.ffmpeg, cp["mp4"], cp["strip"])

            cstate.setdefault("chunks", {})[cid] = {
                "hash": ch_hash,
                "hash_v": 2,
                "start_offset": float(ch.get("start_offset", 0.0)),
                "end_offset": float(ch.get("end_offset", 0.0)),
                "mp4": relativize_project_path(cp["mp4"], base_dir=ctx.project_dir),
                "tail": relativize_project_path(cp["tail"], base_dir=ctx.project_dir) if prev_tail else "",
                "strip": relativize_project_path(cp["strip"], base_dir=ctx.project_dir),
                "frames": int(probe_video_frames(ctx.ffmpeg, cp["mp4"]) or 0),
            }
            cstate_file.write_text(json.dumps(cstate, indent=2), encoding="utf-8")
            chunk_mp4s.append(cp["mp4"])
            norm_pipe.enqueue(c_idx, cp["mp4"], is_cut=(c_idx in cut_indices))
            write_engine_status(ctx, {"state": "rendering", "phase": "stitching" if is_last else "starting", "raw_phase": "Stitching chunks..." if is_last else f"{cid.upper()} complete", "status_text": "Stitching chunks..." if is_last else f"{cid.upper()} complete", "pct": 100.0 if is_last else 0.0, "step": None, "total_steps": None, "chunk_id": "", "chunk_index": None, "chunk_total": len(chunks), "reason": ""}, backend=task_backend, task_stem=out_name)
            print(
                f"[CHUNKS_UPDATED] {json.dumps({'slug': ctx.project_dir.name, 'scene_id': sid, 'chunk_id': cid, 'state': 'rendered', 'chunk_index': c_idx, 'chunk_total': len(chunks)})}",
                flush=True,
            )

        # Stitch normalized seamless active clip (prior chunks already normalized during GPU render)
        full_audio = t_parent.get("audio_guide")
        pre_norm_clips = norm_pipe.finish()
        if not stitch_seamless_chunks(
            ctx.ffmpeg, chunk_mp4s, out_mp4, seam_settings=seam_cfg, fps=fps,
            audio_path=Path(full_audio) if full_audio else None, log_prefix="      ",
            cut_indices=cut_indices, pre_normalized_clips=pre_norm_clips,
        ):
            raise RuntimeError(f"Failed stitching {len(chunk_mp4s)} seamless chunks into {out_mp4.name}")
    except BaseException:
        restore_previous_active_take_if_missing(ctx, sid, out_name, out_mp4)
        raise
    finally:
        norm_pipe.close(cleanup_files=True)

    # Enforce optional monochrome or CRT selective-color discipline before caching tail
    apply_scene_color_discipline(ctx.ffmpeg, out_mp4, sc.get("filters"), fps=fps)
    _mark_chunk_state_flag(cstate, cstate_file, in_progress=False, scene_hash=t_hash)
    extract_lossless_tail(ctx.ffmpeg, out_mp4, overlap_frames, ctx.renders_dir / "tails" / f"{out_name}_ov{overlap_frames}_tail.mp4")

    elapsed = round(time.time() - t_overall_start, 1)
    done_ts = round(time.time(), 3)
    t_store = copy.deepcopy(t_parent)
    t_store["_chunks_summary"] = [cstate.get("chunks", {}).get(str(c.get("id") or f"c{i:02d}"), {}) for i, c in enumerate(chunks, 1)]
    used_aids = record_scene_render_state(ctx, state, t_store, out_name, t_hash, elapsed, done_ts, sc=sc)
    ctx.save_state_hashes(state, updated_keys={out_name}, updated_anchor_ids=used_aids)
    tk_entry = after_scene_render(ctx, sc, None, out_name, out_mp4, t_hash, t_store, elapsed, state, created_at=done_ts)
    return elapsed, done_ts, tk_entry


def restitch_scene_chunks(ctx: Any, sid: str) -> dict[str, Any]:
    """Re-stitches existing raw chunks into active scene MP4 after changing seam normalization controls."""
    from .upscale import resolve_scene_canonical_stem

    sc = next((s for s in ctx.scenes if str(s.get("id") or "").upper() == str(sid).strip().upper()), None)
    if not sc:
        raise ValueError(f"Scene '{sid}' not found.")
    chunks = [c for c in (sc.get("chunks") or []) if isinstance(c, dict)]
    if not chunks:
        raise ValueError(f"Scene '{sid}' has no chunks to restitch.")
    vrspec = ctx.resolve_video_renderer(sc)[1]
    res_str = ctx.resolve_scene_resolution(sc, vrspec)
    fps = float(ctx.model_fps(vrspec))
    out_name, _, _ = resolve_scene_canonical_stem(sc, ctx.renders_dir, res_str)
    out_mp4 = ctx.renders_dir / f"{out_name}.mp4"

    chunk_mp4s: list[Path] = []
    for i, c in enumerate(chunks, 1):
        cid = str(c.get("id") or f"c{i:02d}")
        mp4 = _chunk_paths(ctx, sc["id"], out_name, cid)["mp4"]
        if not mp4.is_file():
            raise FileNotFoundError(f"Chunk '{cid}' has not been rendered yet.")
        chunk_mp4s.append(mp4)

    seam_cfg = normalize_seam_settings(sc.get("seam_settings"))
    stem_a, stem_b = _stem_for_scene(sc)
    sc_start = float(sc["start"])
    sc_end = float(sc["end"])
    h_pad, t_pad = ctx.get_scene_render_padding(sc)
    r_s = round(max(0.0, sc_start - h_pad) * fps) / max(1.0, fps)
    dur = max(0.5, (sc_end + t_pad) - r_s)
    v_f = ctx.valid_video_frames(dur, vrspec)
    wav = ctx.resolve_scene_stereo_audio(sc["id"], stem_a, stem_b, r_s, v_f / fps, v_f) if stem_b else ctx.resolve_scene_audio(sc["id"], stem_a, r_s, v_f / fps, v_f)

    cut_indices = {i for i, c in enumerate(chunks, 1) if i > 1 and str(c.get("anchor") or "").strip()}
    if not stitch_seamless_chunks(ctx.ffmpeg, chunk_mp4s, out_mp4, seam_settings=seam_cfg, fps=fps, audio_path=wav, cut_indices=cut_indices):
        raise RuntimeError(f"Re-stitch failed for {sc['id']}")

    ov = resolve_overlap_frames(vrspec, seam_cfg)
    apply_scene_color_discipline(ctx.ffmpeg, out_mp4, sc.get("filters"), fps=fps)
    act_clip, _ = resolve_manifest_active_take_clip(ctx.project_dir, sc["id"], ctx.renders_dir)
    if act_clip is not None and out_mp4.is_file() and act_clip.resolve() != out_mp4.resolve():
        import shutil; shutil.copy2(str(out_mp4), str(act_clip))
    extract_lossless_tail(ctx.ffmpeg, out_mp4, ov, ctx.renders_dir / "tails" / f"{out_name}_ov{ov}_tail.mp4")
    if ctx.trimmed_dir.is_dir():
        for t in ctx.trimmed_dir.glob(f"*_{sc['id']}_*.mp4"):
            t.unlink(missing_ok=True)
    return {"success": True, "scene_id": sc["id"], "clip": out_mp4.name, "chunk_count": len(chunk_mp4s)}


def finalize_inter_scene_continuation(
    ctx: Any,
    sc: dict,
    out_name: str,
    raw_or_out_mp4: Path,
    vrspec: dict,
    upstream_tail: Path | None,
    upstream_clip: Path | None,
    overlap_frames: int,
) -> None:
    """Strips prepended overlap and normalizes seam for a continuous inter-scene render."""
    if upstream_tail and upstream_tail.is_file() and overlap_frames > 0 and raw_or_out_mp4.is_file():
        stripped_tmp = raw_or_out_mp4.with_name(f".stripped_{raw_or_out_mp4.name}")
        norm_tmp = raw_or_out_mp4.with_name(f".norm_{raw_or_out_mp4.name}")
        strip_overlap_with_pin(ctx.ffmpeg, raw_or_out_mp4, overlap_frames, stripped_tmp, ref_tail_clip=upstream_tail)
        seam_cfg = normalize_seam_settings(sc.get("seam_settings"))
        from .seam_normalize import measure_laplacian_texture_energy, normalize_chunk_against_predecessor

        base_e = measure_laplacian_texture_energy(ctx.ffmpeg, upstream_clip) if (upstream_clip and upstream_clip.is_file() and seam_cfg["texture_clamp"]) else 0.0
        normalize_chunk_against_predecessor(
            ctx.ffmpeg, stripped_tmp, norm_tmp, prev_final_clip=upstream_clip, baseline_texture_energy=base_e, seam_settings=seam_cfg,
        )
        stripped_tmp.unlink(missing_ok=True)
        if norm_tmp.is_file() and norm_tmp.stat().st_size > 1000:
            norm_tmp.replace(raw_or_out_mp4)
    # Cache own tail if any downstream scene references this scene
    scenes = getattr(ctx, "scenes", None) or []
    sid_u = str(sc.get("id") or "").upper()
    has_downstream = any(
        (resolve_upstream_scene(ctx, other) or {}).get("id", "").upper() == sid_u
        for other in scenes
    )
    if has_downstream and raw_or_out_mp4.is_file():
        ov = resolve_overlap_frames(vrspec, sc.get("seam_settings"))
        extract_lossless_tail(ctx.ffmpeg, raw_or_out_mp4, ov, ctx.renders_dir / "tails" / f"{out_name}_ov{ov}_tail.mp4", max_end_frame=_upstream_timeline_end_frame(ctx, sc))


def prepare_inter_scene_task_args(
    ctx: Any,
    sc: dict,
    vrspec: dict,
    target_render_start: float,
    frames: int,
    stem_key: str,
    mode: str,
    default_wav: Path,
) -> tuple[Path | None, int, int, Path, dict | None]:
    """Prepares `(video_source, overlap_frames, eff_frames, eff_wav, chain_meta)` for `continue_from` scenes."""
    if sc.get("chunks"):
        return None, 0, frames, default_wav, None
    up_sc = resolve_upstream_scene(ctx, sc)
    if up_sc is None:
        return None, 0, frames, default_wav, None
    ov = resolve_overlap_frames(vrspec, sc.get("seam_settings"))
    up_clip, up_tail = resolve_upstream_clip_and_tail(ctx, up_sc, ov)
    if up_tail is None or not up_tail.is_file():
        return None, ov, frames, default_wav, {"upstream_sc": up_sc, "upstream_clip": up_clip, "upstream_tail": None, "overlap": ov}
    fps = float(ctx.model_fps(vrspec))
    ov_sec = ov / fps
    req_s = max(0.0, (int(round(target_render_start * fps)) - ov) / max(1.0, fps))
    h_pad, t_pad = ctx.get_scene_render_padding(sc) if hasattr(ctx, "get_scene_render_padding") else (0.0, 0.0)
    raw_dur = max(0.5, (float(sc.get("end", 0)) + t_pad) - max(0.0, float(sc.get("start", 0)) - h_pad))
    eff_frames = ctx.valid_video_frames(raw_dur + ov_sec, vrspec)
    eff_dur = eff_frames / fps
    sid = sc["id"]
    if mode in ("duet_method_a", "duet_a"):
        s_l = sc.get("stem_m") or sc.get("stem_left") or sc.get("stem_l") or "male"
        s_r = sc.get("stem_f") or sc.get("stem_right") or sc.get("stem_r") or "female"
        eff_wav = ctx.resolve_scene_stereo_audio(f"{sid}_cont", s_l, s_r, req_s, eff_dur, eff_frames)
    else:
        eff_wav = ctx.resolve_scene_audio(f"{sid}_cont", stem_key, req_s, eff_dur, eff_frames)
    meta = {"upstream_sc": up_sc, "upstream_clip": up_clip, "upstream_tail": up_tail, "overlap": ov}
    return up_tail, ov, eff_frames, eff_wav, meta


def refresh_runtime_inter_scene_task(ctx: Any, sc: dict, t: dict) -> None:
    """Refreshes `t` with fresh upstream tail just before Stage 2 execution when upstream rendered earlier in the same run."""
    if not sc or sc.get("chunks") or not sc.get("continue_from"):
        return
    from .crt_screen import maybe_refresh_task_dynamic_crt_end
    maybe_refresh_task_dynamic_crt_end(ctx, sc, t)
    c_meta = t.get("_chain_meta")
    if isinstance(c_meta, dict) and c_meta.get("upstream_tail") and Path(c_meta["upstream_tail"]).is_file():
        return
    vrspec = ctx.resolve_video_renderer(sc)[1]
    fps = float(ctx.model_fps(vrspec))
    stem_a, _ = _stem_for_scene(sc)
    default_wav = Path(t["audio_guide"]) if t.get("audio_guide") else Path(".")
    base_frames = int(t.get("video_length") or ctx.valid_video_frames(max(0.5, float(sc["end"]) - float(sc["start"])), vrspec))
    r_start = float(t.get("render_start", sc.get("start", 0.0)))
    vsrc, ov, eff_f, eff_wav, new_meta = prepare_inter_scene_task_args(
        ctx, sc, vrspec, r_start, base_frames, stem_a, str(sc.get("mode") or "solo"), default_wav
    )
    if vsrc and vsrc.is_file():
        configure_continuation_task(t, vsrc, ov, has_end=bool(t.get("image_end")))
        t["video_length"] = eff_f
        if "A" in str(t.get("audio_prompt_type") or ""):
            t["audio_guide"] = str(eff_wav)
        t["_chain_meta"] = new_meta


def postprocess_rendered_scene_chain(
    ctx: Any,
    sc: dict,
    out_name: str,
    out_mp4: Path,
    vrspec: dict,
    chain_meta: dict | None,
    t_dict: dict | None = None,
) -> None:
    """Strips inter-scene overlap, saves `__raw_cont.mp4`, normalizes seam, and caches tail for downstream scenes."""
    cm = chain_meta if isinstance(chain_meta, dict) else {}
    up_tail = cm.get("upstream_tail")
    up_clip = cm.get("upstream_clip")
    ov = int(cm.get("overlap") or 0)
    raw_cont = out_mp4.with_name(f"{out_mp4.stem}__raw_cont.mp4")
    if up_tail and Path(up_tail).is_file() and ov > 0 and out_mp4.is_file():
        strip_overlap_with_pin(ctx.ffmpeg, out_mp4, ov, raw_cont, ref_tail_clip=Path(up_tail))
        seam_cfg = normalize_seam_settings(sc.get("seam_settings"))
        from .seam_normalize import measure_laplacian_texture_energy, normalize_chunk_against_predecessor

        base_e = measure_laplacian_texture_energy(ctx.ffmpeg, Path(up_clip)) if (up_clip and Path(up_clip).is_file() and seam_cfg["texture_clamp"]) else 0.0
        normalize_chunk_against_predecessor(
            ctx.ffmpeg, raw_cont, out_mp4,
            prev_final_clip=Path(up_clip) if up_clip else None,
            baseline_texture_energy=base_e, seam_settings=seam_cfg,
        )
        if t_dict is not None:
            probed_f = int(probe_video_frames(ctx.ffmpeg, out_mp4) or 0)
            fps = float(ctx.model_fps(vrspec))
            if probed_f > 0:
                t_dict["video_length"] = probed_f
                t_dict["render_end"] = round(float(t_dict.get("render_start", 0.0)) + (probed_f / max(1.0, fps)), 4)
    else:
        raw_cont.unlink(missing_ok=True)
    apply_scene_color_discipline(ctx.ffmpeg, out_mp4, sc.get("filters"), fps=float(ctx.model_fps(vrspec)))
    finalize_inter_scene_continuation(ctx, sc, out_name, out_mp4, vrspec, None, None, 0)


def apply_stage3_scene_seam(
    ffmpeg: Path,
    curr_sc: dict | None,
    prev_sc: dict | None,
    prev_dst_clip: Path | None,
    dst_clip: Path,
) -> None:
    """Applies `seam_settings` normalization when `curr_sc` continues from immediately preceding `prev_sc`."""
    if not curr_sc or not prev_sc or not prev_dst_clip or not prev_dst_clip.is_file() or not dst_clip.is_file():
        return
    cf = str(curr_sc.get("continue_from") or "").strip().lower()
    if not cf or cf in ("none", "off", "false", "null"):
        return
    if cf not in ("prev", "previous", "auto") and cf != str(prev_sc.get("id") or "").strip().lower():
        return
    seam_cfg = normalize_seam_settings(curr_sc.get("seam_settings"))
    if not seam_cfg["color_match"] and not seam_cfg["texture_clamp"]:
        return
    from .seam_normalize import measure_laplacian_texture_energy, normalize_chunk_against_predecessor

    base_e = measure_laplacian_texture_energy(ffmpeg, prev_dst_clip) if seam_cfg["texture_clamp"] else 0.0
    tmp_norm = dst_clip.with_name(f".seam_{dst_clip.name}")
    normalize_chunk_against_predecessor(
        ffmpeg, dst_clip, tmp_norm, prev_final_clip=prev_dst_clip, baseline_texture_energy=base_e, seam_settings=seam_cfg,
    )
    if tmp_norm.is_file() and tmp_norm.stat().st_size > 1000:
        tmp_norm.replace(dst_clip)


def run_chunks_queue_step(
    ctx: Any, lazy_session: Any, sc_obj: dict, out_name: str, out_mp4: Path, t: dict, t_hash: str, state: dict,
    idx: int, total_tasks: int, reason: str, queue_summary: list[dict], sync_queue_fn, dummy_render: bool = False,
) -> bool:
    """Executes one queued chunked scene entry from Stage 2 and reports progress/status."""
    print(f"  [{idx:02d}/{total_tasks}] Chunk-chaining {out_mp4.name} [{reason}] ({len(t['_chunks'])} chunks)...", flush=True)
    print(
        f"[QUEUE_ACTIVE] {json.dumps({'idx': idx, 'total': total_tasks, 'filename': out_mp4.name, 'reason': reason, 'backend': str(t.get('_backend') or t.get('backend') or 'local'), 'model': t.get('model_type'), 'frames': t.get('video_length'), 'resolution': t.get('resolution'), 'started_at': round(time.time(), 3)})}",
        flush=True,
    )
    queue_summary[idx - 1]["status"] = "rendering"
    for k in ("pct", "phase", "raw_phase", "status_text", "step", "total_steps", "window_index", "window_count", "estimated_remaining_seconds", "estimated_remaining_str"):
        queue_summary[idx - 1].pop(k, None)
    sync_queue_fn()
    elapsed, done_ts, tk_entry = render_scene_chunks(
        ctx, lazy_session, sc_obj, out_name, out_mp4, t, t_hash, state, idx, total_tasks, reason,
        dummy_render=dummy_render, queue_item=queue_summary[idx - 1], sync_queue_fn=sync_queue_fn,
    )
    was_activated = bool((tk_entry or {}).get("_activated", True))
    queue_summary[idx - 1].update({"status": "completed", "elapsed": elapsed, "completed_at": done_ts, "pct": 100.0})
    if (tk_entry or {}).get("take_id"):
        queue_summary[idx - 1]["take_id"] = tk_entry["take_id"]
    sync_queue_fn()
    chunk_backend = str(t.get("_backend") or t.get("backend") or getattr(ctx, "cli_backend", "") or "local").strip().lower()
    write_engine_status(
        ctx,
        {"state": "completed", "phase": "completed", "raw_phase": "Completed", "pct": 100.0, "elapsed": elapsed, "completed_at": done_ts},
        backend=chunk_backend,
        task_stem=out_name,
    )
    print(
        f"[QUEUE_DONE] {json.dumps({'idx': idx, 'filename': out_mp4.name, 'elapsed': elapsed, 'completed_at': done_ts, 'take_id': (tk_entry or {}).get('take_id'), 'take_number': (tk_entry or {}).get('take_number'), 'activated': was_activated})}",
        flush=True,
    )
    return was_activated


def record_scene_render_state(
    ctx: Any, state: dict, t: dict, out_name: str, t_hash: str, elapsed: float, done_ts: float,
    sc: dict | None = None,
) -> set[str]:
    """Persists task hashes, render settings, scene bounds, and used anchor hashes."""
    state.setdefault("tasks", {})[out_name] = t_hash
    state.setdefault("task_settings", {})[out_name] = render_settings_of(t, base_dir=ctx.project_dir)
    state.setdefault("scene_renders", {})[out_name] = {
        "render_start": t.get("render_start", 0.0),
        "render_end": t.get("render_end", 0.0),
        "frames": t.get("video_length", 0),
        "elapsed": elapsed,
        "completed_at": done_ts,
    }
    used_aids: set[str] = set()
    cand_paths = [Path(t[img_k]) for img_k in ("image_start", "image_end") if t.get(img_k)]
    if sc is None and hasattr(ctx, "scenes"):
        sc = next((s for s in (ctx.scenes or []) if str(out_name).upper().startswith(f"{str(s.get('id') or '').upper()}_")), None)
    if isinstance(sc, dict) and sc.get("chunks"):
        cand_paths.extend(p for _, p in _collect_chunk_anchor_paths(ctx, sc))
    for img_p in cand_paths:
        if img_p and img_p.exists():
            aid_k = extract_anchor_id(img_p.name)
            if aid_k.startswith("A") and aid_k[1:].rstrip("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ").isdigit():
                state.setdefault("anchor_file_hashes", {})[aid_k] = _file_sha256(img_p)
                used_aids.add(aid_k)
    return used_aids


def estimate_chunked_scene_render_time(
    sc: dict, ctx=None, resolution: str = "1344x768", calibration_alpha: float = 1.0, backend: str = "local"
) -> dict:
    """Estimates total render time for a subdivided scene by summing its independent chunks."""
    from .media_utils import estimate_scene_render_time, format_duration_estimate

    chunks = [c for c in (sc.get("chunks") or []) if isinstance(c, dict)]
    sc_start = float(sc.get("start", 0.0) or 0.0)
    vrspec = ctx.resolve_video_renderer(sc)[1] if (ctx is not None and hasattr(ctx, "resolve_video_renderer")) else {"model_type": "minimax_h3_fl2va_pruned_pdd"}
    fps = float(ctx.model_fps(vrspec)) if (ctx is not None and hasattr(ctx, "model_fps")) else 24.0
    ov_s = resolve_overlap_frames(vrspec, sc.get("seam_settings")) / max(1.0, fps)
    has_up = bool(str(sc.get("continue_from") or "").strip())

    chunk_ests: list[dict] = []
    for i, ch in enumerate(chunks):
        c_s = sc_start + float(ch.get("start_offset", 0.0) or 0.0)
        c_e = sc_start + float(ch.get("end_offset", 5.0) or 5.0)
        sub = copy.deepcopy(sc)
        sub.pop("chunks", None)
        sub["start"] = round(max(0.0, c_s - (ov_s if (i > 0 or has_up) else 0.0)), 3)
        sub["end"] = round(c_e, 3)
        if i > 0:
            sub["render_pad_start"] = 0.0
            sub.pop("pad_start", None); sub.pop("head_overlap", None)
        if i < len(chunks) - 1:
            sub["render_pad_end"] = 0.0
            sub.pop("anchor_end", None); sub.pop("pad_end", None); sub.pop("tail_overlap", None)
        chunk_ests.append(estimate_scene_render_time(sub, ctx=ctx, resolution=resolution, calibration_alpha=calibration_alpha, backend=backend))

    tot_sec = round(sum(float(e.get("estimated_seconds") or 0.0) for e in chunk_ests), 1)
    ch_secs = [round(float(e.get("estimated_seconds") or 0.0), 1) for e in chunk_ests]
    first_pass = (chunk_ests[0].get("passes") or [{}])[0]
    res_out = chunk_ests[0].get("resolution", resolution)
    per_f = int(first_pass.get("frames") or 124)
    any_split = any(bool(e.get("is_split_window")) for e in chunk_ests)
    regime = "split_window" if any_split else "chunked"
    n_tot_f = sum(int(e.get("frames") or per_f) for e in chunk_ests)
    pass_entry = {
        "frames": per_f, "estimated_seconds": tot_sec, "estimated_str": format_duration_estimate(tot_sec),
        "is_split_window": any_split, "regime": regime, "chunk_count": len(chunks), "chunk_estimates": ch_secs,
        "next_quantum_max_sec": float(first_pass.get("next_quantum_max_sec") or 5.0),
        "window_count": sum(int(e.get("window_count") or 1) for e in chunk_ests) if any_split else 1,
        "model_id": first_pass.get("model_id", "1"), "resolution": res_out,
    }
    return {
        "estimated_seconds": tot_sec, "estimated_str": format_duration_estimate(tot_sec), "frames": per_f,
        "total_chunk_frames": n_tot_f, "chunk_count": len(chunks), "chunk_estimates": ch_secs, "resolution": res_out,
        "effective_duration": round(float(sc.get("end", 0.0) or 0.0) - sc_start, 2),
        "head_pad": float(chunk_ests[0].get("head_pad") or 0.0), "tail_pad": float(chunk_ests[-1].get("tail_pad") or 0.0),
        "window_count": pass_entry["window_count"], "regime": regime, "is_split_window": any_split,
        "next_quantum_max_sec": pass_entry["next_quantum_max_sec"], "quantum_headroom_sec": 0.0,
        "split_savings_seconds": 0.0, "split_savings_str": "", "is_duet": False,
        "pass_count": 1, "passes": [pass_entry],
    }


def compute_chunked_remaining_seconds(
    itm: dict, eng_src: dict | None, eff_est_sec: float, elapsed_live: float, pct: float, step: int
) -> float | None:
    """Computes chunk-aware remaining seconds so chunk 1's 0-100% progress adds unstarted tail chunks."""
    import re as _re

    tag = itm.get("active_chunk") if isinstance(itm.get("active_chunk"), dict) else None
    c_idx = int((tag or {}).get("chunk_index") or 0)
    c_tot = int((tag or {}).get("chunk_total") or itm.get("chunk_count") or 0)
    if not c_idx or c_tot < 2:
        for r_src in ((eng_src or {}).get("reason"), itm.get("reason")):
            m = _re.search(r"\((c\d{2,})(?:\s+(\d+)/(\d+))?\)", str(r_src or ""), _re.I)
            if m and m.group(2) and m.group(3):
                c_idx, c_tot = int(m.group(2)), int(m.group(3))
                break
    if c_idx < 1 or c_tot < 2:
        return None
    raw_ests = itm.get("chunk_estimates")
    c_ests = [float(x) for x in raw_ests] if (isinstance(raw_ests, list) and len(raw_ests) == c_tot) else [float(eff_est_sec) / c_tot] * c_tot
    idx0 = max(0, min(c_tot - 1, c_idx - 1))
    cur_base = max(10.0, c_ests[idx0])
    if str((eng_src or {}).get("state") or "") == "completed" or pct >= 99.5:
        cur_rem, future_scale = 0.0, 1.0
    elif step >= 1 and 5.0 <= pct < 99.5 and elapsed_live > 0:
        p_frac = max(0.05, min(0.99, pct / 100.0))
        w = p_frac ** 1.2
        obs_tot = elapsed_live / p_frac
        cur_rem = max(5.0, ((1.0 - w) * cur_base + w * obs_tot) - elapsed_live)
        future_scale = (1.0 - w) + w * max(0.5, min(2.5, obs_tot / cur_base))
    else:
        cur_rem, future_scale = max(5.0, cur_base - max(0.0, elapsed_live)), 1.0
    future_rem = sum(c_ests[idx0 + 1:]) * future_scale
    return round(max(5.0 if idx0 < c_tot - 1 else 0.0, cur_rem + future_rem), 1)


