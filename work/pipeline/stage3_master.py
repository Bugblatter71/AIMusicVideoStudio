import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from .context import ProjectContext
from .media_utils import (
    probe_has_audio_stream,
    probe_video_dimensions,
    probe_video_duration,
    probe_video_fps,
    probe_video_frames,
    resolve_rendered_clip_path,
)
from .prompts import resolve_master_resolution
from .project_paths import resolve_manifest_active_take_clip


def _emit_stitch_progress(pct: int, phase: str, detail: str = "", current: int = 0, total: int = 0) -> None:
    payload = {"pct": max(0, min(100, int(pct))), "phase": phase, "detail": detail, "current": current, "total": total}
    print(f"[MASTER_STITCH_PROGRESS] {json.dumps(payload)}", flush=True)


def _run_ffmpeg_checked(cmd: list[str], step_desc: str, log_prefix: str = "") -> bool:
    proc = subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace"
    )
    rc = 0 if proc is None else getattr(proc, "returncode", 0)
    if rc == 0:
        return True
    out_txt = getattr(proc, "stdout", "") or ""
    lines = [ln.strip() for ln in out_txt.splitlines() if ln.strip()]
    tail = " | ".join(lines[-8:])[:500] if lines else f"exit code {rc}"
    print(f"{log_prefix}[Error] [MASTER_STITCH_FAILED] FFmpeg {step_desc} failed (exit {rc}): {tail}", flush=True)
    return False


def build_stage3_ffmpeg_extra_filters(ffmpeg_filters: dict | None) -> tuple[list[str], list[str]]:
    """Builds optional Stage 3 FFmpeg filters: (pre_scale=[hqdn3d], post_scale=[deband, eq, cas])."""
    if not isinstance(ffmpeg_filters, dict) or not ffmpeg_filters:
        return [], []
    pre_f: list[str] = []
    post_f: list[str] = []

    denoise = float(ffmpeg_filters.get("denoise") or 0.0)
    if denoise > 0.001:
        luma = round(denoise, 2)
        chroma = round(luma * 0.75, 2)
        lt = round(luma * 1.5, 2)
        ct = round(chroma * 1.5, 2)
        pre_f.append(f"hqdn3d={luma:.2f}:{chroma:.2f}:{lt:.2f}:{ct:.2f}")

    if ffmpeg_filters.get("deband"):
        post_f.append("deband=1thr=0.02:2thr=0.02:3thr=0.02:blur=1")

    eq = ffmpeg_filters.get("eq") if isinstance(ffmpeg_filters.get("eq"), dict) else {}
    br = float(eq.get("brightness", 0.0) or 0.0)
    ct = float(eq.get("contrast", 1.0) if eq.get("contrast") is not None else 1.0)
    sa = float(eq.get("saturation", 1.0) if eq.get("saturation") is not None else 1.0)
    ga = float(eq.get("gamma", 1.0) if eq.get("gamma") is not None else 1.0)
    if abs(br) > 0.001 or abs(ct - 1.0) > 0.001 or abs(sa - 1.0) > 0.001 or abs(ga - 1.0) > 0.001:
        post_f.append(f"eq=brightness={br:.3f}:contrast={ct:.3f}:saturation={sa:.3f}:gamma={ga:.3f}")

    cas = float(ffmpeg_filters.get("cas") or 0.0)
    if cas > 0.001:
        post_f.append(f"cas=strength={cas:.2f}")

    return pre_f, post_f


def build_stage3_scale_filters(
    res_str: str,
    scale_algo: str = "lanczos",
    sharpen: float = 0.0,
    preserve_aspect: bool = True,
    src_dims: tuple[int, int] | None = None,
    crop_align: str = "center",
    ffmpeg_filters: dict | None = None,
) -> list[str]:
    """Builds FFmpeg filter chain for scaling/cropping and Stage 3 polish without degrading native pixels.

    - Exact match (src_w == w and src_h == h): skips scale, crop, and unsharp; applies pre/post extra filters if set.
    - Same-width vertical trim (src_w == w and src_h > h, e.g. 1920x1088 -> 1920x1080):
      pure center crop (4px top + 4px bottom) with zero resampling and no unsharp halos.
    - Source >= target in both dimensions: downscales smoothly without sharpening halos.
    - Source < target in either dimension: applies aspect-safe upscale + crop + optional unsharp.
    """
    w, h = [int(v) for v in res_str.split(":")]
    algo = scale_algo if scale_algo in ("lanczos", "bicubic", "spline", "bilinear", "neighbor") else "lanczos"
    pre_f, post_f = build_stage3_ffmpeg_extra_filters(ffmpeg_filters)
    filters = [*pre_f]
    did_upscale = src_dims is None

    if src_dims is not None:
        sw, sh = int(src_dims[0]), int(src_dims[1])
        if sw == w and sh == h:
            return [*filters, *post_f, "setsar=1:1"]
        if sw == w and sh > h and preserve_aspect:
            extra_h = sh - h
            y_off = 0 if crop_align == "top" else (extra_h if crop_align == "bottom" else extra_h // 2)
            return [*filters, f"crop={w}:{h}:0:{y_off}", *post_f, "setsar=1:1"]
        did_upscale = (sw < w) or (sh < h)

    if preserve_aspect:
        filters.append(f"scale={w}:{h}:force_original_aspect_ratio=increase:flags={algo}")
        filters.append(f"crop={w}:{h}")
    else:
        filters.append(f"scale={w}:{h}:flags={algo}")
    filters.extend(post_f)
    if did_upscale and sharpen > 0.001:
        luma_amt = round(min(1.5, max(0.05, float(sharpen) * 1.2)), 2)
        filters.append(f"unsharp=5:5:{luma_amt}:5:5:0.0")
    filters.append("setsar=1:1")
    return filters


def resolve_scene_fade_filters(
    fade_dur: float,
    fade_end_s: float | None,
    sc_start: float,
    sc_end: float,
    timeline_end_s: float,
) -> tuple[str, list[str]]:
    """Computes (cache_sig, vf_filters) for a scene overlapping the master fade-out window."""
    dur_val = max(0.0, float(fade_dur or 0.0))
    end_limit = max(0.0, float(timeline_end_s or 0.0))
    explicit_end = fade_end_s is not None and str(fade_end_s).strip() != ""
    fade_end_t = max(0.0, min(end_limit, float(fade_end_s))) if explicit_end else end_limit
    fade_start_t = max(0.0, fade_end_t - dur_val)
    active = dur_val > 0.0005 or (explicit_end and fade_end_t < end_limit - 0.0005)
    if (not active) or sc_end <= fade_start_t + 0.0005:
        return "nofade", []
    if sc_start >= fade_end_t - 0.0005:
        return "black", ["drawbox=c=black:t=fill"]
    eff_d = max(0.001, fade_end_t - fade_start_t)
    if fade_start_t >= sc_start - 0.0005:
        rel_st = max(0.0, fade_start_t - sc_start)
        return f"fade{rel_st:.3f}_{eff_d:.3f}", [f"fade=t=out:st={rel_st:.3f}:d={eff_d:.3f}"]
    pre_off = sc_start - fade_start_t
    return (
        f"fadecont{pre_off:.3f}_{eff_d:.3f}",
        [f"setpts=PTS-STARTPTS+{pre_off:.6f}/TB", f"fade=t=out:st=0.000:d={eff_d:.3f}", "setpts=PTS-STARTPTS"],
    )


def _ensure_master_gap_clip(
    ctx: ProjectContext,
    gap_clip: Path,
    trim_cache: dict,
    gap_frames: int,
    gap_sig: str,
    res_str: str,
    log_prefix: str = "",
) -> bool:
    """Create or reuse a tv-range black filler clip so timeline gaps preserve downstream audio sync."""
    if gap_clip.exists() and trim_cache.get(gap_clip.name) == gap_sig:
        return True
    res_tag = res_str.replace(":", "x")
    ok = _run_ffmpeg_checked(
        [
            str(ctx.ffmpeg), "-y", "-f", "lavfi",
            "-i", f"color=c=black:s={res_tag}:r={ctx.fps}",
            "-vf", "scale=out_range=tv,format=yuv420p,setsar=1:1",
            "-frames:v", str(gap_frames),
            "-an", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-color_range", "tv", "-pix_fmt", "yuv420p",
            str(gap_clip),
        ],
        f"gap filler {gap_clip.name}",
        log_prefix=log_prefix,
    )
    if ok:
        trim_cache[gap_clip.name] = gap_sig
    return ok


def _concat_entry_path(clip_path: Path, concat_dir: Path) -> str:
    try:
        return Path(os.path.relpath(clip_path.resolve(), concat_dir.resolve())).as_posix()
    except (OSError, ValueError):
        return clip_path.as_posix()


def _is_decodable_anchor_image(ffmpeg: Path, a_path: Path) -> bool:
    if not (a_path.is_file() and a_path.stat().st_size > 0):
        return False
    try:
        with open(a_path, "rb") as fh:
            hdr = fh.read(16)
    except OSError:
        return False
    if (
        hdr.startswith(b"\xff\xd8\xff")
        or hdr.startswith(b"\x89PNG\r\n\x1a\n")
        or (len(hdr) >= 12 and hdr[:4] == b"RIFF" and hdr[8:12] == b"WEBP")
        or hdr.startswith((b"GIF87a", b"GIF89a", b"BM"))
    ):
        return True
    dims = probe_video_dimensions(ffmpeg, a_path)
    return bool(dims and dims[0] > 0 and dims[1] > 0)


def resolve_placeholder_segments(
    ctx: ProjectContext,
    sc: dict,
    curr_sc: dict | None,
    start_frame: int,
    end_frame: int,
    sc_start: float,
) -> list[tuple[int, int, Path | None]]:
    """Partitions a placeholder scene into `(start_frame, end_frame, anchor_path_or_none)` segments.

    When a scene has `chunks` and chunks specify their own start `anchor`, each cut switches
    to that chunk's start image while continuation chunks keep holding the current shot image.
    Consecutive segments sharing the same resolved image path are merged to preserve exact frame sync.
    """
    sc_src = curr_sc or sc
    scene_anchor_raw = str(sc_src.get("anchor") or sc.get("anchor") or "").strip()
    chunks = [c for c in (sc_src.get("chunks") or []) if isinstance(c, dict)]

    def _resolve_existing(raw_ref: str) -> Path | None:
        if not raw_ref:
            return None
        _, a_path = ctx.resolve_anchor_path(raw_ref)
        return a_path if _is_decodable_anchor_image(ctx.ffmpeg, a_path) else None

    if not chunks:
        return [(start_frame, end_frame, _resolve_existing(scene_anchor_raw))]

    fps = float(getattr(ctx, "fps", 24) or 24)
    orig_start = float(sc_src.get("start", sc_start) if "start" in sc_src else sc_start)
    cur_anchor_raw = scene_anchor_raw
    raw_spans: list[tuple[int, int, Path | None]] = []
    cursor_f = start_frame

    for idx, ch in enumerate(chunks):
        raw_a = str(ch.get("anchor") or "").strip()
        if idx == 0:
            cur_anchor_raw = raw_a or scene_anchor_raw
        elif raw_a:
            cur_anchor_raw = raw_a
        is_last = idx == len(chunks) - 1
        c_end_abs = orig_start + float(ch.get("end_offset", 0.0) or 0.0)
        seg_e_f = end_frame if is_last else max(start_frame, min(end_frame, int(round(c_end_abs * fps))))
        if seg_e_f <= cursor_f:
            continue
        raw_spans.append((cursor_f, seg_e_f, _resolve_existing(cur_anchor_raw)))
        cursor_f = seg_e_f

    if cursor_f < end_frame:
        if raw_spans:
            s_f, _, l_path = raw_spans[-1]
            raw_spans[-1] = (s_f, end_frame, l_path)
        else:
            raw_spans.append((start_frame, end_frame, _resolve_existing(scene_anchor_raw)))

    merged: list[tuple[int, int, Path | None]] = []
    for s_f, e_f, eff_path in raw_spans:
        if merged and merged[-1][2] == eff_path:
            ms, _, mp = merged[-1]
            merged[-1] = (ms, e_f, mp)
        else:
            merged.append((s_f, e_f, eff_path))
    return merged or [(start_frame, end_frame, _resolve_existing(scene_anchor_raw))]


def _build_placeholder_ffmpeg_cmd(
    ctx: ProjectContext,
    segs: list[tuple[int, int, Path | None]],
    target_frames: int,
    res_tag: str,
    ph_scale_filters: list[str],
    timeline_end_s: float,
    raw_fade_end: float | None,
    dst_placeholder: Path,
) -> list[str]:
    """Builds the FFmpeg command to render a single- or multi-segment scene placeholder."""
    fps = float(ctx.fps)
    out_args = [
        "-frames:v", str(target_frames),
        "-an", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
        "-color_range", "tv", "-pix_fmt", "yuv420p",
        str(dst_placeholder),
    ]
    if len(segs) == 1:
        s_f, e_f, seg_path = segs[0]
        _, fade_f = resolve_scene_fade_filters(ctx.fade_out_last_s, raw_fade_end, s_f / fps, e_f / fps, timeline_end_s)
        if seg_path is not None:
            vf = [
                *ph_scale_filters,
                "scale=out_range=tv",
                "format=yuv420p",
                f"fps={ctx.fps}",
                f"tpad=stop_mode=clone:stop={max(0, target_frames - 1)}",
                f"trim=end_frame={target_frames}",
                "setpts=PTS-STARTPTS",
                *fade_f,
            ]
            return [str(ctx.ffmpeg), "-nostdin", "-y", "-framerate", str(ctx.fps), "-i", str(seg_path), "-vf", ",".join(vf), *out_args]
        return [
            str(ctx.ffmpeg), "-y", "-f", "lavfi",
            "-i", f"color=c=black:s={res_tag}:r={ctx.fps}",
            "-vf", "scale=out_range=tv,format=yuv420p,setsar=1:1",
            *out_args,
        ]

    cmd = [str(ctx.ffmpeg), "-nostdin", "-y"]
    fc_parts: list[str] = []
    v_labels: list[str] = []
    for m, (s_f, e_f, seg_path) in enumerate(segs):
        seg_frames = max(1, e_f - s_f)
        _, fade_f = resolve_scene_fade_filters(ctx.fade_out_last_s, raw_fade_end, s_f / fps, e_f / fps, timeline_end_s)
        if seg_path is not None:
            cmd.extend(["-framerate", str(ctx.fps), "-i", str(seg_path)])
            chain = [
                *ph_scale_filters,
                "scale=out_range=tv",
                "format=yuv420p",
                f"fps={ctx.fps}",
                f"tpad=stop_mode=clone:stop={max(0, seg_frames - 1)}",
                f"trim=end_frame={seg_frames}",
                "setpts=PTS-STARTPTS",
                *fade_f,
            ]
        else:
            dur_pad = (seg_frames + 2) / max(1.0, fps)
            cmd.extend(["-f", "lavfi", "-i", f"color=c=black:s={res_tag}:r={ctx.fps}:d={dur_pad:.3f}"])
            chain = [f"trim=end_frame={seg_frames}", "setpts=PTS-STARTPTS", "scale=out_range=tv", "format=yuv420p", "setsar=1:1"]
        lbl = f"[v{m}]"
        fc_parts.append(f"[{m}:v]{','.join(chain)}{lbl}")
        v_labels.append(lbl)
    fc_parts.append(f"{''.join(v_labels)}concat=n={len(segs)}:v=1:a=0,format=yuv420p[vout]")
    return [*cmd, "-filter_complex", ";".join(fc_parts), "-map", "[vout]", *out_args]


def assemble_progressive_master(
    ctx: ProjectContext,
    scene_meta: list[dict],
    log_prefix: str = "",
    progressive: bool = False,
) -> bool:
    """Assembles a full-song master video from start to finish.
    Uses rendered AI video clips where available, and loops high-res anchor portraits as storyboard
    placeholders for scenes that have not yet been rendered.
    Supports head-offset trimming for clips generated with render overlap padding.
    Safely handles Windows media player file locks.
    """
    if not scene_meta:
        print(f"{log_prefix}[Error] [MASTER_STITCH_FAILED] No scenes configured for master video assembly.", flush=True)
        return False

    state = ctx.load_state_hashes()
    scene_renders = state.setdefault("scene_renders", {})
    trim_cache = state.setdefault("trim_cache", {})

    ctx.update_master_output()
    resolved_master = resolve_master_resolution(ctx, progressive=progressive)
    res_str = resolved_master.replace("x", ":")
    scale_algo = str(ctx.project_cfg.get("master_scale_algorithm") or "lanczos").strip().lower()
    if scale_algo not in ("lanczos", "bicubic", "spline", "bilinear", "neighbor"):
        scale_algo = "lanczos"
    try:
        sharpen = max(0.0, min(1.0, float(ctx.project_cfg.get("master_sharpen") or 0.0)))
    except (ValueError, TypeError):
        sharpen = 0.0

    res_tag = res_str.replace(":", "x")
    target_tw, target_th = [int(v) for v in res_str.split(":")]
    scale_filters = build_stage3_scale_filters(res_str, scale_algo=scale_algo, sharpen=sharpen, preserve_aspect=True)
    concat_lines = []
    last_idx = len(scene_meta) - 1
    rendered_count = 0
    placeholder_count = 0

    ctx.trimmed_dir.mkdir(parents=True, exist_ok=True)
    if ctx.generate_review_strips:
        ctx.strips_dir.mkdir(parents=True, exist_ok=True)

    project_scenes_by_id = {
        s["id"]: s for s in getattr(ctx, "scenes", [])
        if isinstance(s, dict) and "id" in s
    }

    total_scenes = max(1, len(scene_meta))
    last_sc_end = max(
        (float(project_scenes_by_id.get(s["id"], {}).get("end", s.get("end", 0.0))) for s in scene_meta),
        default=0.0,
    )
    timeline_end_s = last_sc_end if last_sc_end > 0 else float(ctx.total_duration or 0.0)
    raw_fade_end = getattr(
        ctx,
        "fade_out_end_s",
        ctx.project_cfg.get("fade_out_end_seconds") if isinstance(getattr(ctx, "project_cfg", None), dict) else None,
    )
    _emit_stitch_progress(2, "Preparing scenes", f"Checking {len(scene_meta)} scenes for {res_tag} master...", 0, total_scenes)
    prev_end_frame: int | None = None
    prev_end_s: float = 0.0
    first_sc_start_s: float | None = None
    prev_seam_sc: dict | None = None
    prev_seam_dst: Path | None = None

    for i, sc in enumerate(scene_meta):
        sid = sc["id"]
        curr_sc = project_scenes_by_id.get(sid)
        sc_start = float(curr_sc["start"]) if (curr_sc and "start" in curr_sc) else float(sc["start"])
        sc_end = float(curr_sc["end"]) if (curr_sc and "end" in curr_sc) else float(sc["end"])
        canonical_stem = re.sub(r"\(\d+\)$", "", Path(sc["clip"]).stem)
        act_clip, act_tk = resolve_manifest_active_take_clip(ctx.project_dir, sid, ctx.renders_dir)
        if act_clip is not None and act_clip.is_file() and act_clip.stat().st_size > 50000:
            src_clip = act_clip
        else:
            src_clip = resolve_rendered_clip_path(ctx.renders_dir, canonical_stem, promote=True)
        dst_clip = ctx.trimmed_dir / f"{i:02d}_{sid}_{res_tag}.mp4"
        dst_placeholder = ctx.trimmed_dir / f"{i:02d}_{sid}_placeholder_{res_tag}.mp4"

        # Lock exact frame bounds on the master fps grid (eliminates cumulative timing drift)
        raw_start_frame = int(round(sc_start * ctx.fps))
        end_frame = int(round(sc_end * ctx.fps))
        if first_sc_start_s is None:
            first_sc_start_s = sc_start
        if prev_end_frame is not None and raw_start_frame < prev_end_frame:
            overlap_s = prev_end_s - sc_start
            print(
                f"{log_prefix}[Warning] Scene {sid} ({sc_start:.2f}s–{sc_end:.2f}s) overlaps previous scene end "
                f"({prev_end_s:.2f}s) by {overlap_s:.2f}s; clamping stitched start to {prev_end_s:.2f}s to preserve audio sync.",
                flush=True,
            )
            if end_frame <= prev_end_frame:
                print(f"{log_prefix}[Warning] Skipping scene {sid} covered completely by previous scene end ({prev_end_s:.2f}s).", flush=True)
                continue
            sc_start = prev_end_frame / ctx.fps
            start_frame = prev_end_frame
        elif prev_end_frame is not None and raw_start_frame > prev_end_frame:
            gap_frames = raw_start_frame - prev_end_frame
            gap_s = gap_frames / ctx.fps
            print(
                f"{log_prefix}[Warning] Timeline gap of {gap_s:.2f}s before scene {sid} ({prev_end_s:.2f}s–{sc_start:.2f}s); "
                f"inserting {gap_frames} filler frame(s) to preserve downstream audio sync.",
                flush=True,
            )
            gap_clip = ctx.trimmed_dir / f"{i:02d}_{sid}_gap_{res_tag}.mp4"
            gap_sig = f"gap_{prev_end_frame}_{raw_start_frame}_{res_str}_{ctx.fps}"
            if not _ensure_master_gap_clip(ctx, gap_clip, trim_cache, gap_frames, gap_sig, res_str, log_prefix=log_prefix):
                return False
            concat_lines.append(f"file '{_concat_entry_path(gap_clip, ctx.trimmed_dir)}'")
            start_frame = raw_start_frame
        else:
            start_frame = raw_start_frame
        prev_end_frame = end_frame
        prev_end_s = sc_end
        sc_dur = max(0.001, round(sc_end - sc_start, 3))
        dur = sc_dur
        target_frames = max(1, end_frame - start_frame)

        # Retrieve render_start for offset trimming (prioritizing active take / physical render info)
        r_info = scene_renders.get((act_tk or {}).get("out_name") or canonical_stem) or scene_renders.get(canonical_stem) or scene_renders.get(src_clip.stem)
        if src_clip.exists() and act_tk and act_tk.get("render_start") is not None:
            render_start = float(act_tk["render_start"])
        elif src_clip.exists() and r_info and "render_start" in r_info:
            render_start = float(r_info["render_start"])
        elif sc.get("render_start") is not None:
            render_start = float(sc["render_start"])
        elif r_info and "render_start" in r_info:
            render_start = float(r_info["render_start"])
        else:
            render_start = sc_start

        # Head offset into the rendered clip to reach timeline edit start
        head_offset_s = max(0.0, sc_start - render_start) + ctx.trim_first_frame_s
        src_dims = probe_video_dimensions(ctx.ffmpeg, src_clip) if (src_clip.exists() and src_clip.stat().st_size > 50000) else None
        dims_tag = f"{src_dims[0]}x{src_dims[1]}" if src_dims else "unk"
        is_two_pass = str((curr_sc or sc).get("mode") or "").lower() in ("duet", "duet_method_b", "two_pass_gva", "gva_male_left_silent_right")
        sc_filters = ctx.resolve_scene_filters(curr_sc or sc, pass_num=2 if is_two_pass else None) if hasattr(ctx, "resolve_scene_filters") else {}
        ff_cfg = sc_filters.get("ffmpeg") or {}
        ff_pre, ff_post = build_stage3_ffmpeg_extra_filters(ff_cfg)
        ff_sig = "|".join([*ff_pre, *ff_post])
        fade_sig, fade_filters = resolve_scene_fade_filters(
            ctx.fade_out_last_s, raw_fade_end, sc_start, sc_end, timeline_end_s
        )
        trim_sig = f"{sc_start:.3f}_{sc_end:.3f}_{head_offset_s:.3f}_{target_frames}_{res_str}_{scale_algo}_{sharpen:.2f}_{ctx.fps}_{dims_tag}_tv2_center_{fade_sig}"
        if act_tk and act_tk.get("take_id"):
            trim_sig = f"{trim_sig}_{act_tk['take_id']}"
        if ff_sig:
            trim_sig = f"{trim_sig}_{ff_sig}"
        raw_cont_src = src_clip.with_name(f"{src_clip.stem}__raw_cont.mp4") if (curr_sc and curr_sc.get("continue_from") and not curr_sc.get("chunks")) else None
        raw_cont_fresh = bool(raw_cont_src and raw_cont_src.is_file() and raw_cont_src.stat().st_size > 1000 and (not src_clip.is_file() or raw_cont_src.stat().st_mtime >= src_clip.stat().st_mtime - 5.0))
        eff_src_clip = raw_cont_src if raw_cont_fresh else src_clip
        if curr_sc and curr_sc.get("continue_from") and prev_seam_sc and prev_seam_dst and prev_seam_dst.is_file():
            seam_raw = curr_sc.get("seam_settings") or {}
            seam_hash = hashlib.md5(json.dumps(seam_raw, sort_keys=True).encode("utf-8")).hexdigest()[:12]
            trim_sig = f"{trim_sig}_cf_{prev_seam_sc.get('id')}_{round(prev_seam_dst.stat().st_mtime, 1)}_{seam_hash}"

        if eff_src_clip.exists() and eff_src_clip.stat().st_size > 50000:
            rendered_count += 1
            active_clip = dst_clip
            clip_scale_filters = build_stage3_scale_filters(
                res_str, scale_algo=scale_algo, sharpen=sharpen, preserve_aspect=True,
                src_dims=src_dims, crop_align="center", ffmpeg_filters=ff_cfg,
            )
            needs_encode = (
                (not dst_clip.exists())
                or (dst_clip.stat().st_mtime < eff_src_clip.stat().st_mtime)
                or (trim_cache.get(dst_clip.name) != trim_sig)
            )
            if not needs_encode and dst_clip.exists():
                clip_fps = probe_video_fps(ctx.ffmpeg, dst_clip)
                if clip_fps is None or abs(clip_fps - ctx.fps) > 0.1:
                    needs_encode = True
                else:
                    dims = probe_video_dimensions(ctx.ffmpeg, dst_clip)
                    if dims != (target_tw, target_th):
                        needs_encode = True
                    else:
                        cframes = probe_video_frames(ctx.ffmpeg, dst_clip)
                        if cframes is not None and cframes != target_frames:
                            needs_encode = True
            if needs_encode:
                _emit_stitch_progress(5 + int((i / total_scenes) * 70), f"Trimming & scaling scene {i + 1}/{total_scenes} ({sid})", f"Encoding {dst_clip.name}", i + 1, total_scenes)
                trim_offset_s = head_offset_s
                if trim_offset_s > 0.0005:
                    clip_dur = probe_video_duration(ctx.ffmpeg, eff_src_clip)
                    if clip_dur is not None and clip_dur > 0:
                        max_trim = max(0.0, float(clip_dur) - (1.0 / max(1, ctx.fps)))
                        trim_offset_s = min(trim_offset_s, max_trim)
                vf_filters = []
                if trim_offset_s > 0.0005:
                    vf_filters.extend([
                        f"trim=start={trim_offset_s:.3f}",
                        "setpts=PTS-STARTPTS",
                    ])
                vf_filters.extend([
                    "tpad=stop_mode=clone:stop=-1",
                    *clip_scale_filters,
                    f"fps={ctx.fps}",
                    "scale=out_range=tv",
                    "format=yuv420p",
                    *fade_filters,
                ])
                if not _run_ffmpeg_checked(
                    [
                        str(ctx.ffmpeg), "-y", "-i", str(eff_src_clip),
                        "-vf", ",".join(vf_filters),
                        "-frames:v", str(target_frames),
                        "-an", "-c:v", "libx264", "-preset", "fast", "-crf", "16", "-color_range", "tv", "-pix_fmt", "yuv420p",
                        str(dst_clip),
                    ],
                    f"scene {sid} trim/scale",
                    log_prefix=log_prefix,
                ):
                    return False
                from .seamless_chain import apply_stage3_scene_seam
                apply_stage3_scene_seam(ctx.ffmpeg, curr_sc, prev_seam_sc, prev_seam_dst, dst_clip)
                trim_cache[dst_clip.name] = trim_sig
            elif i == 0 or i == last_idx or (i + 1) % 4 == 0:
                _emit_stitch_progress(5 + int(((i + 1) / total_scenes) * 70), f"Verifying cached scenes ({i + 1}/{total_scenes})", f"Scene {sid} up-to-date", i + 1, total_scenes)
            prev_seam_sc, prev_seam_dst = curr_sc, dst_clip
            if dst_placeholder.exists():
                try:
                    dst_placeholder.unlink()
                except Exception:
                    pass
        else:
            prev_seam_sc, prev_seam_dst = None, None
            placeholder_count += 1
            active_clip = dst_placeholder
            segs = resolve_placeholder_segments(ctx, sc, curr_sc, start_frame, end_frame, sc_start)
            seg_sig = "|".join(f"{e_f - s_f}:{(p.name if p else '0')}" for s_f, e_f, p in segs)
            ph_sig = f"{trim_sig}_{seg_sig}"
            max_anchor_mtime = max((p.stat().st_mtime for _, _, p in segs if p is not None and p.is_file()), default=0.0)
            needs_encode = (
                (not dst_placeholder.exists())
                or (max_anchor_mtime > 0 and dst_placeholder.stat().st_mtime < max_anchor_mtime)
                or (trim_cache.get(dst_placeholder.name) != ph_sig)
            )
            if not needs_encode and dst_placeholder.exists():
                ph_fps = probe_video_fps(ctx.ffmpeg, dst_placeholder)
                if ph_fps is None or abs(ph_fps - ctx.fps) > 0.1:
                    needs_encode = True
                else:
                    dims = probe_video_dimensions(ctx.ffmpeg, dst_placeholder)
                    if dims != (target_tw, target_th):
                        needs_encode = True
                    else:
                        cframes = probe_video_frames(ctx.ffmpeg, dst_placeholder)
                        if cframes is not None and cframes != target_frames:
                            needs_encode = True
            if needs_encode:
                img_cnt = sum(1 for _, _, p in segs if p is not None)
                detail_msg = f"Encoding {dst_placeholder.name}" + (f" ({img_cnt} chunk anchors)" if len(segs) > 1 else "")
                _emit_stitch_progress(5 + int((i / total_scenes) * 70), f"Building placeholder {i + 1}/{total_scenes} ({sid})", detail_msg, i + 1, total_scenes)
                ph_scale_filters = build_stage3_scale_filters(res_str, scale_algo=scale_algo, sharpen=sharpen, preserve_aspect=True, ffmpeg_filters=ff_cfg) if ff_cfg else scale_filters
                cmd = _build_placeholder_ffmpeg_cmd(
                    ctx, segs, target_frames, res_tag, ph_scale_filters, timeline_end_s, raw_fade_end, dst_placeholder,
                )
                if not _run_ffmpeg_checked(cmd, f"placeholder {sid}", log_prefix=log_prefix):
                    return False
                trim_cache[dst_placeholder.name] = ph_sig

        concat_lines.append(f"file '{_concat_entry_path(active_clip, ctx.trimmed_dir)}'")

        if ctx.generate_review_strips:
            strip_jpg = ctx.strips_dir / f"review_{sid}.jpg"
            n_thumbs = max(2, min(30, round(dur / 1.0)))
            r = n_thumbs / max(0.5, dur)
            if not strip_jpg.exists() or (src_clip.exists() and strip_jpg.stat().st_mtime < src_clip.stat().st_mtime) or needs_encode:
                _run_ffmpeg_checked(
                    [
                        str(ctx.ffmpeg), "-y", "-i", str(active_clip),
                        "-vf", f"fps={r:.4f},scale=-1:144,tile={n_thumbs}x1",
                        "-frames:v", "1", "-q:v", "2", str(strip_jpg),
                    ],
                    f"review strip {sid}",
                    log_prefix=log_prefix,
                )

    ctx.save_state_hashes(state, updated_sections={"trim_cache"})

    concat_txt = ctx.trimmed_dir / "concat_list.txt"
    concat_txt.write_text("\n".join(concat_lines), encoding="utf-8")

    scene_span = (
        round(prev_end_s - first_sc_start_s, 3)
        if (first_sc_start_s is not None and prev_end_s > first_sc_start_s)
        else sum(
            float(project_scenes_by_id.get(s["id"], {}).get("end", s.get("end", 0.0)))
            - float(project_scenes_by_id.get(s["id"], {}).get("start", s.get("start", 0.0)))
            for s in scene_meta
        )
    )
    total_dur = scene_span if scene_span > 0 else float(ctx.total_duration or 0.0)
    tmp_output = ctx.master_output.with_suffix(".tmp.mp4")

    _emit_stitch_progress(82, "Muxing master video & audio", f"Concatenating {len(scene_meta)} scenes ({rendered_count} clips, {placeholder_count} placeholders) at {res_tag}...", total_scenes, total_scenes)

    has_master_audio = (
        bool(ctx.master_audio)
        and ctx.master_audio.is_file()
        and ctx.master_audio.stat().st_size > 100
        and probe_has_audio_stream(ctx.ffmpeg, ctx.master_audio)
    )
    if has_master_audio:
        audio_inputs = ["-i", str(ctx.master_audio)]
    else:
        print(f"{log_prefix}[Warning] Master audio '{ctx.master_audio.name if ctx.master_audio else 'missing'}' not found or has no audio stream; muxing silent stereo audio track.", flush=True)
        audio_inputs = ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]

    if not _run_ffmpeg_checked(
        [
            str(ctx.ffmpeg), "-y",
            "-f", "concat", "-safe", "0", "-i", str(concat_txt),
            *audio_inputs,
            "-map", "0:v:0", "-map", "1:a:0",
            "-r", str(ctx.fps),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "16", "-color_range", "tv", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "320k",
            "-t", f"{total_dur:.3f}",
            str(tmp_output),
        ],
        "master concat/mux",
        log_prefix=log_prefix,
    ):
        tmp_output.unlink(missing_ok=True)
        return False

    _emit_stitch_progress(96, "Finalizing master MP4", f"Writing {ctx.master_output.name}...", total_scenes, total_scenes)

    try:
        for attempt in range(6):
            try:
                if ctx.master_output.exists():
                    ctx.master_output.unlink()
                shutil.move(str(tmp_output), str(ctx.master_output))
                break
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.15)
        status_msg = f"{rendered_count}/{len(scene_meta)} scenes rendered"
        if placeholder_count > 0:
            status_msg += f", {placeholder_count} anchor placeholders"
        else:
            status_msg += " (100% complete)"
        _emit_stitch_progress(100, "Complete", f"{ctx.master_output.name} ({status_msg})", total_scenes, total_scenes)
        print(f"{log_prefix}[Progressive Master Updated] -> {ctx.master_output.name} ({status_msg})", flush=True)
        return True
    except PermissionError:
        print(f"{log_prefix}[Error] [MASTER_FILE_LOCKED] {ctx.master_output.name} is currently open in a player or another program. Close the player to update the master video.", flush=True)
        if tmp_output.exists():
            try:
                tmp_output.unlink()
            except Exception:
                pass
        return False
    except Exception as e:
        print(f"{log_prefix}[Error] [MASTER_STITCH_FAILED] Could not update master output file: {e}", flush=True)
        return False


def run_stage3_assemble_master(ctx: ProjectContext, scene_meta: list[dict]) -> bool:
    print("\n" + "=" * 72, flush=True)
    print("STAGE 3: Assembling Flash-Free Master Video & Extracting Review Strips", flush=True)
    print("=" * 72, flush=True)

    return assemble_progressive_master(ctx, scene_meta, log_prefix="  ")
