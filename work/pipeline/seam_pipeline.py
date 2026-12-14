"""Background CPU pipeline for incremental chunk normalization while GPU renders next chunks."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .media_utils import _file_sha256, _sha256, probe_video_duration
from .prompts import (
    adapt_video_prompt,
    build_ref2va_prompt,
    compile_modular_scene_prompt,
    expand_variables,
    extract_anchor_id,
    resolve_explicit_image_refs,
    resolve_marker_prompt,
    resolve_ref2va_task_inputs,
    resolve_scene_negative_prompt,
    resolve_scene_refs,
    strip_dangling_ref_tags,
)
from .upscale import stage2_filters_hash_payload
from .seam_normalize import (
    measure_laplacian_texture_energy,
    normalize_chunk_against_predecessor,
    normalize_seam_settings,
    resolve_chunk_anchors,
)


def chunk_paths(ctx: Any, sid: str, out_name: str, cid: str) -> dict[str, Path]:
    """Resolves per-chunk staging paths under `renders/chunks/<sid>`."""
    cdir = ctx.renders_dir / "chunks" / sid
    return {
        "dir": cdir,
        "state": cdir / "chunk_state.json",
        "raw": cdir / f".raw_{out_name}__{cid}.mp4",
        "mp4": cdir / f"{out_name}__{cid}.mp4",
        "tail": cdir / f"{out_name}__{cid}_tail.mp4",
        "strip": cdir / f"{out_name}__{cid}_strip.jpg",
    }


def gen_chunk_strip(ffmpeg: Path, mp4_path: Path, strip_path: Path) -> None:
    """Renders a 5-frame thumbnail strip for a finished chunk clip."""
    if not mp4_path.is_file():
        return
    try:
        dur = max(0.5, float(probe_video_duration(ffmpeg, mp4_path) or 2.0))
        r = 5.0 / dur
        strip_path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [str(ffmpeg), "-y", "-v", "error", "-i", str(mp4_path), "-vf", f"fps={r:.4f},scale=-1:120,tile=5x1", "-frames:v", "1", "-q:v", "3", str(strip_path)],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


class ChunkNormPipeline:
    """Runs sequential chunk color/texture normalization on CPU in parallel with GPU chunk rendering."""

    def __init__(self, ffmpeg: Path, staging_dir: Path, seam_settings: dict | None = None) -> None:
        self.ffmpeg = Path(ffmpeg)
        self.cfg = normalize_seam_settings(seam_settings)
        self.tmp_dir = Path(staging_dir) / f".norm_pipe_{os.getpid()}_{threading.get_ident()}"
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mvg_chunk_norm")
        self._futures: list[Future[tuple[Path, float]]] = []
        self._prev_future: Future[tuple[Path, float]] | None = None
        self._closed = False

    def enqueue(self, chunk_idx: int, chunk_clip: Path, is_cut: bool = False) -> None:
        """Schedules normalization for `chunk_clip` right after it finishes on GPU (or is reused)."""
        if self._closed:
            raise RuntimeError("ChunkNormPipeline already closed")
        src = Path(chunk_clip)
        prev_fut = self._prev_future
        cut_now = (chunk_idx == 1) or bool(is_cut) or (prev_fut is None)
        norm_dst = self.tmp_dir / f"norm_{chunk_idx:02d}_{src.name}"

        def _work() -> tuple[Path, float]:
            if cut_now:
                base_e = measure_laplacian_texture_energy(self.ffmpeg, src) if self.cfg["texture_clamp"] else 0.0
                return src, base_e
            prev_clip, base_e = prev_fut.result()
            out_clip = normalize_chunk_against_predecessor(
                self.ffmpeg,
                src,
                norm_dst,
                prev_final_clip=prev_clip,
                baseline_texture_energy=base_e,
                seam_settings=self.cfg,
            )
            return out_clip, base_e

        fut = self._executor.submit(_work)
        self._futures.append(fut)
        self._prev_future = fut

    def finish(self) -> list[Path]:
        """Waits for all queued CPU chunk normalizations and returns ordered paths."""
        return [fut.result()[0] for fut in self._futures]

    def close(self, cleanup_files: bool = True) -> None:
        """Shuts down background CPU worker and optionally removes staging artifacts."""
        if not self._closed:
            self._closed = True
            for fut in self._futures:
                fut.cancel()
            self._executor.shutdown(wait=True, cancel_futures=True)
        if cleanup_files:
            shutil.rmtree(self.tmp_dir, ignore_errors=True)


def is_previous_chain_run_complete(
    cstate: dict,
    chunks: list[dict],
    t_hash: str,
    out_existed_before: bool,
    ctx: Any,
    sid: str,
    out_name: str,
) -> bool:
    """Returns True only when the prior chunked run completed all chunks and stitched cleanly."""
    if not out_existed_before or bool(cstate.get("in_progress")):
        return False
    if "complete" in cstate:
        if not cstate.get("complete"):
            return False
        if cstate.get("scene_hash") and cstate.get("scene_hash") != t_hash:
            return False
    stored = cstate.get("chunks") or {}
    for c_idx, ch in enumerate(chunks, 1):
        cid = str(ch.get("id") or f"c{c_idx:02d}")
        cp = chunk_paths(ctx, sid, out_name, cid)
        if not (stored.get(cid) or {}).get("hash") or not cp["mp4"].is_file() or cp["mp4"].stat().st_size <= 1000:
            return False
    return True


def mark_chunk_state_flag(
    cstate: dict,
    cstate_file: Path,
    *,
    in_progress: bool,
    scene_hash: str | None = None,
) -> None:
    """Persists whether a chunked scene run is mid-flight (`in_progress`) or cleanly stitched."""
    cstate["in_progress"] = bool(in_progress)
    cstate["complete"] = not bool(in_progress)
    if scene_hash:
        cstate["scene_hash"] = scene_hash
    cstate_file.parent.mkdir(parents=True, exist_ok=True)
    cstate_file.write_text(json.dumps(cstate, indent=2), encoding="utf-8")


def _resolve_chunk_prompt_and_refs(
    ctx: Any,
    sc: dict,
    vrspec: dict,
    c_prompt_raw: str,
    c_prompt: str,
    c_refs: list[Path],
    ch_start: Path,
    ch_end: Path | None,
    *,
    ch: dict | None = None,
) -> tuple[str, list[tuple[str, str]], dict[str, Any]]:
    """Mirrors `make_video_task` prompt/character/ref resolution so chunk hashes catch ref/character edits."""
    from .fal_catalog import is_ref2va_spec
    from .ltx_refs import (
        get_video_ref_mode,
        is_ltx2_ref_spec,
        resolve_ltx2_hash_refs,
        resolve_msr_remove_bg_flag,
    )
    from .video_guides import supports_end_anchor_for_task

    p_style = vrspec.get("prompt_style", "h3")
    variables = getattr(ctx, "variables", None) or {}
    expanded = expand_variables(c_prompt, variables)
    is_ref2va = is_ref2va_spec(vrspec)
    ltx_ref = is_ltx2_ref_spec(vrspec)
    supports_refs = False if ltx_ref else bool(vrspec.get("supports_image_refs", is_ref2va))
    supports_end = supports_end_anchor_for_task(vrspec, sc=sc, ch=ch, is_ref2va=is_ref2va)
    has_end = bool(supports_end and ch_end and Path(ch_end).exists())

    proj_dir = getattr(ctx, "project_dir", Path("."))
    vshared = getattr(ctx, "video_shared_cfg", None) or {}
    has_explicit, explicit_refs = resolve_explicit_image_refs(proj_dir, sc=sc, ch=ch, vshared=vshared)
    adapted, resolved_refs, missing_explicit = resolve_ref2va_task_inputs(
        c_prompt, expanded,
        tag_lookup=getattr(ctx, "tag_lookup", None),
        supports_refs=supports_refs,
        fallback_refs=c_refs,
        explicit_refs=explicit_refs,
        has_explicit=has_explicit,
        has_end=has_end,
        prompt_style=p_style,
        variables=variables,
    )

    adapted = re.sub(r"[ \t]+\n", "\n", adapted)
    adapted = re.sub(r"\n{2,}", "\n", adapted).strip()

    ref_meta: dict[str, Any] = {"has_end": has_end, "supports_refs": supports_refs}
    if ltx_ref:
        ref_mode = get_video_ref_mode(vrspec)
        if ref_mode in ("ltx2_msr", "ltx2_ingredients"):
            ref_meta["ref_mode"] = ref_mode
            ltx_refs = resolve_ltx2_hash_refs(ctx, sc, vrspec, c_prompt_raw, ch_start, pass_num=None, ch=ch)
            if ref_mode == "ltx2_msr":
                msr_bg = bool(sc.get("msr_use_start_as_bg", True))
                ref_meta["msr_bg"] = msr_bg
                subj_only = (
                    ltx_refs[1:]
                    if (msr_bg and ch_start and ltx_refs and ltx_refs[0] == ch_start and len(ltx_refs) > 1)
                    else ltx_refs
                )
                ref_meta["msr_rmbg"] = resolve_msr_remove_bg_flag(ctx, sc, vrspec, subj_only)
            resolved_refs = list(ltx_refs)
            missing_explicit = []

    ref_sigs = [
        (Path(p).name, _file_sha256(Path(p)) if Path(p).is_file() else f"missing:{p}")
        for p in resolved_refs
    ] + [(f"missing:{p.name}", "missing") for p in missing_explicit]
    return adapted, ref_sigs, ref_meta


def compute_chunk_render_hash(
    ctx: Any,
    sc: dict,
    ch: dict,
    vrspec: dict,
    res_str: str,
    model_type: str | None,
    c_prompt_raw: str,
    c_prompt: str,
    c_seed: int,
    c_refs: list[Path],
    ch_start: Path,
    ch_end: Path | None,
    v_frames: int,
    target_chunk_frames: int,
    eff_ov: int,
    up_tail_hash: str,
    eff_a: str,
    eff_b: str,
    audio_s: float,
    gen_dur: float,
    task_backend: str,
) -> str:
    """Computes a full-parity cache key for one sub-chunk matching all GPU task inputs."""
    from .fal_catalog import read_local_config, resolve_fal_route, resolve_minimax_route

    eff_backend = str(task_backend or "local").strip().lower()
    if eff_backend in ("remote_wgp", "remote", "remote_gpu"):
        eff_backend = "local"
    vshared = getattr(ctx, "video_shared_cfg", None) or {}
    adapted_prompt, ref_sigs, ref_meta = _resolve_chunk_prompt_and_refs(
        ctx, sc, vrspec, c_prompt_raw, c_prompt, c_refs, ch_start, ch_end, ch=ch,
    )
    eff_up = ctx.resolve_scene_spatial_upsampling(sc, vrspec, res_str=res_str, pass_num=None)
    _, neg_sig = resolve_scene_negative_prompt(sc, vrspec, vshared, pass_num=None)
    filters_payload = stage2_filters_hash_payload(ctx.resolve_scene_filters(sc, vrspec, pass_num=None), eff_up)

    if "config" in vrspec or "config" in vshared:
        eff_config = vrspec.get("config", vshared.get("config", ""))
    elif "video_vae" in vrspec or "video_vae" in vshared:
        vvae = vrspec.get("video_vae", vshared.get("video_vae", ""))
        eff_config = f",{vvae}" if vvae and not str(vvae).startswith(",") else vvae
    else:
        eff_config = ""

    find_stem = getattr(ctx, "_find_stem_path", None)
    stem_a_p = find_stem(eff_a) if callable(find_stem) else None
    stem_b_p = find_stem(eff_b) if (eff_b and callable(find_stem)) else None

    payload: dict[str, Any] = {
        "v": 2,
        "cid": str(ch.get("id") or ""),
        "res": res_str,
        "model": model_type,
        "prompt_style": vrspec.get("prompt_style", "h3"),
        "upscale": eff_up,
        "prompt_raw": c_prompt,
        "prompt": adapted_prompt,
        "neg_prompt": neg_sig,
        "filters": filters_payload,
        "seed": int(c_seed),
        "vframes": int(v_frames),
        "tf": int(target_chunk_frames),
        "ov": int(eff_ov),
        "up": up_tail_hash,
        "end_a": _file_sha256(Path(ch_end)) if (ch_end and Path(ch_end).is_file()) else "",
        "refs": ref_sigs,
        "ref_meta": ref_meta,
        "stem_a": eff_a,
        "stem_b": eff_b,
        "stem_a_sha": _file_sha256(Path(stem_a_p)) if (stem_a_p and Path(stem_a_p).is_file()) else "",
        "stem_b_sha": _file_sha256(Path(stem_b_p)) if (stem_b_p and Path(stem_b_p).is_file()) else "",
        "audio_s": round(float(audio_s), 4),
        "gen_dur": round(float(gen_dur), 4),
        "steps": vrspec.get("num_inference_steps", vshared.get("num_inference_steps", 8)),
        "phases": vrspec.get("guidance_phases", vshared.get("guidance_phases", 1)),
        "solver": vrspec.get("sample_solver", vshared.get("sample_solver", "euler")),
        "flow_shift": (
            vrspec.get("flow_shift", vshared.get("flow_shift", 12.0))
            if ("flow_shift" in vrspec or "flow_shift" in vshared)
            else None
        ),
        "force_fps": str(vrspec.get("force_fps", vshared.get("force_fps", ""))),
        "repeat_gen": vrspec.get("repeat_generation", vshared.get("repeat_generation", 1)),
        "multi_prompts": vrspec.get("multi_prompts_gen_type", vshared.get("multi_prompts_gen_type", "FG")),
        "img_mode": vrspec.get("image_mode", vshared.get("image_mode", 0)),
        "ipt": str(vrspec.get("image_prompt_type", vshared.get("image_prompt_type", "S"))),
        "apt": str(vrspec.get("audio_prompt_type", vshared.get("audio_prompt_type", ""))),
        "sw": [
            vrspec.get("sliding_window_size", vshared.get("sliding_window_size", 362)),
            vrspec.get("sliding_window_overlap", vshared.get("sliding_window_overlap", 18)),
            vrspec.get("sliding_window_discard_last_frames", vshared.get("sliding_window_discard_last_frames", 0)),
            vrspec.get("sliding_window_trim_first_frames", vshared.get("sliding_window_trim_first_frames", 0)),
        ],
        "skip_cache": [
            vrspec.get("skip_steps_cache_type", vshared.get("skip_steps_cache_type", "")),
            vrspec.get("skip_steps_multiplier", vshared.get("skip_steps_multiplier", 0.08)),
        ],
        "custom_settings": dict(vrspec.get("custom_settings", vshared.get("custom_settings", {})) or {}),
        "ref_rel_sz": vrspec.get("image_refs_relative_size", vshared.get("image_refs_relative_size", 100)),
        "rm_bg_ref": vrspec.get("remove_background_images_ref", vshared.get("remove_background_images_ref", 0)),
        "config": eff_config,
        "backend": eff_backend,
    }
    from .video_guides import video_guide_hash_payload
    vg_h = video_guide_hash_payload(getattr(ctx, "project_dir", Path(".")), vrspec, sc=sc, ch=ch)
    if vg_h:
        payload["video_guide"] = vg_h
    if eff_backend in ("fal", "minimax"):
        custom_app = read_local_config(getattr(ctx, "project_dir", None)).get("custom_fal_app", "")
        if eff_backend == "fal":
            payload["fal_endpoint"] = resolve_fal_route(vrspec, sc=sc, stage="video", custom_fal_app=custom_app)["endpoint"]
        else:
            payload["minimax_model"] = resolve_minimax_route(vrspec, sc=sc, resolution=res_str)["minimax_model"]
    return _sha256(payload)


def _is_real_chunk_hash(val: Any) -> bool:
    s = str(val or "").strip().lower()
    return len(s) == 16 and all(c in "0123456789abcdef" for c in s)


def compute_chunk_step_params(
    ctx: Any,
    sc: dict,
    ch: dict,
    c_idx: int,
    total_chunks: int,
    vrspec: dict,
    fps: float,
    head_pad: float,
    tail_pad: float,
    sc_start: float,
    base_seed: int,
    stem_a: str,
    stem_b: str,
    raw_base_prompt: str,
    anchor_start: Path,
    anchor_end: Path | None,
    overlap_frames: int,
    has_prev_tail: bool,
) -> dict[str, Any]:
    """Computes deterministic timing, anchors, prompt, seed, refs, and audio stem params for one sub-chunk."""
    cid = str(ch.get("id") or f"c{c_idx:02d}")
    is_first, is_last = (c_idx == 1), (c_idx == total_chunks)
    ch_start, ch_end, force_cut = resolve_chunk_anchors(ctx, ch, is_last, anchor_start, anchor_end)
    if ch_end is not None:
        from .crt_screen import is_crt_screen_from_start_enabled, resolve_dynamic_crt_anchor_end

        if is_crt_screen_from_start_enabled(sc, ch):
            ch_end = resolve_dynamic_crt_anchor_end(
                ctx, sc, ch_end, ch=ch, anchor_start=anchor_start, overlap_frames=overlap_frames,
            )
    use_cont = bool(not force_cut and has_prev_tail)
    c_abs_s = max(0.0, sc_start + float(ch.get("start_offset", 0.0)) - (head_pad if is_first else 0.0))
    c_abs_e = sc_start + float(ch.get("end_offset", 5.0)) + (tail_pad if is_last else 0.0)
    c_start_f, c_end_f = int(round(c_abs_s * fps)), int(round(c_abs_e * fps))
    target_chunk_frames = max(2, c_end_f - c_start_f)
    c_new_dur = target_chunk_frames / max(1.0, fps)

    eff_ov = overlap_frames if use_cont else 0
    req_dur = c_new_dur + (eff_ov / fps)
    v_frames = ctx.valid_video_frames(req_dur, vrspec)
    if use_cont and v_frames <= eff_ov + 4:
        v_frames = ctx.valid_video_frames(req_dur + 0.5, vrspec)
    gen_dur = v_frames / fps
    audio_s = max(0.0, (c_start_f - eff_ov) / max(1.0, fps))

    c_prompt_raw = str(ch.get("prompt") or "").strip() or raw_base_prompt
    c_prompt = resolve_marker_prompt(c_prompt_raw, audio_s, ctx.markers, fps=fps)
    c_seed = int(ch.get("seed") if ch.get("seed") is not None else (base_seed + c_idx - 1))
    c_refs = ctx.resolve_chunk_image_refs(sc, ch, c_prompt_raw) if hasattr(ctx, "resolve_chunk_image_refs") else ctx.resolve_scene_image_refs(sc, c_prompt_raw)
    ch_st = str(ch.get("stem") or "").strip()
    eff_a, eff_b = (ch_st, "") if ch_st else (stem_a, stem_b)
    return {
        "cid": cid, "is_first": is_first, "is_last": is_last,
        "ch_start": ch_start, "ch_end": ch_end, "force_cut": force_cut, "use_cont": use_cont,
        "c_abs_s": c_abs_s, "c_abs_e": c_abs_e, "target_frames": target_chunk_frames, "dur": c_new_dur,
        "eff_ov": eff_ov, "v_frames": v_frames, "gen_dur": gen_dur, "audio_s": audio_s,
        "c_prompt_raw": c_prompt_raw, "c_prompt": c_prompt, "c_seed": c_seed, "c_refs": c_refs,
        "eff_a": eff_a, "eff_b": eff_b,
    }


def collect_scene_chunk_anchor_paths(ctx: Any, sc: dict) -> list[tuple[str, Path]]:
    """Returns deduplicated `(anchor_id, path)` pairs across all chunk `anchor` and `anchor_end` fields."""
    out: list[tuple[str, Path]] = []
    seen: set[str] = set()
    for ch in (sc.get("chunks") or []):
        if not isinstance(ch, dict):
            continue
        for k in ("anchor", "anchor_end"):
            raw = str(ch.get(k) or "").strip()
            if not raw or not hasattr(ctx, "resolve_anchor_path"):
                continue
            aid, p = ctx.resolve_anchor_path(raw)
            key = f"{aid}:{str(p).lower()}"
            if key not in seen:
                seen.add(key)
                out.append((aid, p))
    return out


def evaluate_scene_chunks_status(
    ctx: Any,
    sc: dict,
    out_name: str,
    *,
    vrspec: dict | None = None,
    res_str: str = "",
    task_backend: str = "",
    live_cid: str = "",
    stored_anchor_hashes: dict[str, str] | None = None,
    scene_is_stale: bool = False,
) -> dict[str, Any]:
    """Single source of truth for per-chunk freshness across UI `/chunks`, `/queue`, and Stage 2 checks."""
    from .ltx_refs import collect_scene_active_ref_paths
    from .seamless_chain import _scene_canonical_clip, _stem_for_scene, resolve_overlap_frames, resolve_upstream_scene

    chunks = [c for c in (sc.get("chunks") or []) if isinstance(c, dict)]
    if not chunks or ctx is None:
        return {"chunks": [], "done_count": 0, "has_stale": False, "has_cache": False, "stale_reason": ""}

    sid = str(sc.get("id") or "")
    vrspec = vrspec or ctx.resolve_video_renderer(sc)[1]
    fps = float(ctx.model_fps(vrspec))
    res_str = res_str or ctx.resolve_scene_resolution(sc, vrspec)
    task_backend = str(task_backend or sc.get("backend") or "local").strip().lower()
    if task_backend in ("remote_wgp", "remote", "remote_gpu"):
        task_backend = "local"

    seam_cfg = normalize_seam_settings(sc.get("seam_settings"))
    overlap_frames = resolve_overlap_frames(vrspec, seam_cfg)
    head_pad, tail_pad = ctx.get_scene_render_padding(sc)
    sc_start = float(sc.get("start", 0.0) or 0.0)
    base_seed = int(sc.get("seed") if sc.get("seed") is not None else 1000)
    _, anchor_start = ctx.resolve_anchor_path(sc.get("anchor", ""))
    _, anchor_end = ctx.resolve_anchor_path(sc["anchor_end"]) if sc.get("anchor_end") else ("", None)
    stem_a, stem_b = _stem_for_scene(sc)
    raw_base_prompt = compile_modular_scene_prompt(sc, pass_num=None)

    cdir = ctx.renders_dir / "chunks" / sid
    cstate_file = cdir / "chunk_state.json"
    cstate: dict[str, Any] = {}
    if cstate_file.is_file():
        try:
            cstate = json.loads(cstate_file.read_text(encoding="utf-8"))
        except Exception:
            cstate = {}
    stored_chunks = cstate.get("chunks") or {}
    has_cache = bool(stored_chunks)

    # Lightweight upstream tail lookup without spawning ffmpeg
    prev_tail: Path | None = None
    up_clip_path: Path | None = None
    up_sc = resolve_upstream_scene(ctx, sc)
    if up_sc is not None:
        up_stem, up_clip = _scene_canonical_clip(ctx, up_sc)
        up_clip_path = up_clip if (up_clip and up_clip.is_file()) else None
        cand_tail = ctx.renders_dir / "tails" / f"{up_stem}_ov{int(overlap_frames)}_tail.mp4"
        if up_clip_path and cand_tail.is_file() and cand_tail.stat().st_size > 500 and cand_tail.stat().st_mtime >= up_clip_path.stat().st_mtime - 0.05:
            prev_tail = cand_tail

    out_chunks: list[dict[str, Any]] = []
    done_n = 0
    cascade_stale = False
    first_reason = ""
    live_l = str(live_cid or "").strip().lower()

    for c_idx, ch in enumerate(chunks, 1):
        cid = str(ch.get("id") or f"c{c_idx:02d}")
        s_off = round(float(ch.get("start_offset", 0.0)), 2)
        e_off = round(float(ch.get("end_offset", 5.0)), 2)
        cp = chunk_paths(ctx, sid, out_name, cid)
        is_live = bool(live_l and cid.lower() == live_l)
        st_ent = stored_chunks.get(cid) or {}
        mp4_ok = (not is_live) and bool(out_name) and cp["mp4"].is_file() and cp["mp4"].stat().st_size > 1000
        strip_ok = cp["strip"].is_file()
        frames = int(st_ent.get("frames") or 0)

        has_prev_tail = bool((not cascade_stale) and prev_tail is not None and prev_tail.is_file())
        prm = compute_chunk_step_params(
            ctx, sc, ch, c_idx, len(chunks), vrspec, fps, head_pad, tail_pad, sc_start,
            base_seed, stem_a, stem_b, raw_base_prompt, anchor_start, anchor_end,
            overlap_frames, has_prev_tail,
        )
        ch_start, ch_end = prm["ch_start"], prm["ch_end"]
        stored_hash = st_ent.get("hash")
        real_hash_mode = _is_real_chunk_hash(stored_hash)
        is_v2_hash = int(st_ent.get("hash_v") or 0) >= 2
        c_up_stale = bool(
            c_idx == 1 and up_sc is not None and not prm["force_cut"]
            and (
                up_clip_path is None
                or ((is_v2_hash or scene_is_stale) and mp4_ok and cp["mp4"].stat().st_mtime < up_clip_path.stat().st_mtime - 0.05)
            )
        )

        fresh = False
        stale_why = ""
        if is_live:
            cascade_stale = True
            stale_why = f"CHUNK {cid.upper()} RENDERING"
        elif cascade_stale:
            stale_why = f"UPSTREAM CHUNK STALE ({cid.upper()})"
        elif c_up_stale:
            cascade_stale = True
            stale_why = "UPSTREAM SCENE CLIP CHANGED"
        elif not mp4_ok:
            cascade_stale = True
            stale_why = f"CHUNK {cid.upper()} MISSING"
        elif real_hash_mode:
            tail_ok = prm["is_last"] or (cp["tail"].is_file() and cp["tail"].stat().st_size > 500)
            mp4_mt = cp["mp4"].stat().st_mtime
            anc_bad = ""
            for a_raw in (ch.get("anchor"), ch.get("anchor_end")):
                if not str(a_raw or "").strip():
                    continue
                a_id, a_p = ctx.resolve_anchor_path(a_raw)
                if a_p.is_file() and (mp4_mt < a_p.stat().st_mtime or (isinstance(stored_anchor_hashes, dict) and stored_anchor_hashes.get(a_id) and _file_sha256(a_p) != stored_anchor_hashes.get(a_id))):
                    anc_bad = f"ANCHOR {a_id} UPDATED ({cid.upper()})"
                    break
            ref_bad = ""
            if not anc_bad:
                from .ltx_refs import describe_ref_path_origin
                for rp in collect_scene_active_ref_paths(ctx, sc, vrspec, prm["c_prompt_raw"], pass_num=None, ch=ch):
                    if rp.is_file() and mp4_mt < rp.stat().st_mtime:
                        src_tag = describe_ref_path_origin(ctx, sc, rp, prm["c_prompt_raw"], ch=ch)
                        ref_bad = f"REF {rp.name} NEWER ON DISK ({cid.upper()}, {src_tag})" if src_tag else f"REF {rp.name} NEWER ON DISK ({cid.upper()})"
                        break
            t_ok = (
                "start_offset" not in st_ent or "end_offset" not in st_ent
                or (abs(float(st_ent["start_offset"]) - float(s_off)) <= 0.02 and abs(float(st_ent["end_offset"]) - float(e_off)) <= 0.02)
            )
            hash_mismatch = False
            if is_v2_hash or scene_is_stale:
                up_hash = _file_sha256(prev_tail) if (prm["use_cont"] and prev_tail and prev_tail.is_file()) else (f"anchor:{_file_sha256(ch_start)}" if ch_start.is_file() else "none")
                ch_hash = compute_chunk_render_hash(
                    ctx, sc, ch, vrspec, res_str, vrspec.get("model_type"),
                    prm["c_prompt_raw"], prm["c_prompt"], prm["c_seed"], prm["c_refs"],
                    ch_start, ch_end, prm["v_frames"], prm["target_frames"], prm["eff_ov"], up_hash,
                    prm["eff_a"], prm["eff_b"], prm["audio_s"], prm["gen_dur"], task_backend,
                )
                hash_mismatch = (stored_hash != ch_hash)
            if anc_bad:
                cascade_stale = True
                stale_why = anc_bad
            elif ref_bad:
                cascade_stale = True
                stale_why = ref_bad
            elif not tail_ok:
                cascade_stale = True
                stale_why = f"CHUNK {cid.upper()} TAIL MISSING"
            elif not t_ok:
                cascade_stale = True
                stale_why = f"CHUNK {cid.upper()} TIMING CHANGED"
            elif hash_mismatch:
                cascade_stale = True
                stale_why = f"CHUNK {cid.upper()} EDITED"
            else:
                fresh = True
        else:
            if "start_offset" in st_ent and "end_offset" in st_ent:
                t_ok = abs(float(st_ent["start_offset"]) - float(s_off)) <= 0.02 and abs(float(st_ent["end_offset"]) - float(e_off)) <= 0.02
            else:
                t_ok = True
            if t_ok:
                fresh = True
            else:
                cascade_stale = True
                stale_why = f"CHUNK {cid.upper()} TIMING CHANGED"

        if fresh:
            done_n += 1
            prev_tail = cp["tail"] if (not prm["is_last"] and cp["tail"].is_file()) else None
        else:
            prev_tail = None
            if not first_reason and stale_why:
                first_reason = stale_why

        out_chunks.append({
            "id": cid, "start_offset": s_off, "end_offset": e_off,
            "duration": round(max(0.1, e_off - s_off), 2),
            "prompt": str(ch.get("prompt") or ""), "seed": ch.get("seed"),
            "rendered": fresh, "rendering": is_live, "frames": frames,
            "mp4_name": cp["mp4"].name, "strip_name": cp["strip"].name,
            "mp4_mtime": int(cp["mp4"].stat().st_mtime) if fresh and cp["mp4"].is_file() else 0,
            "strip_mtime": int(cp["strip"].stat().st_mtime) if strip_ok else 0,
            "stale_reason": stale_why,
        })

    return {
        "chunks": out_chunks,
        "done_count": done_n,
        "has_stale": any(not c["rendered"] for c in out_chunks),
        "has_cache": has_cache,
        "stale_reason": first_reason,
    }
