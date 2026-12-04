"""Model-agnostic signal & frame normalization utilities for seamless clip chaining.

Provides:
- Lossless tail clip extraction (CRF 0 x264) for Wan2GP `video_source` continuation
- `refresh_pin` cross-correlation overlap stripping (prevents doubled/dropped seam frames)
- `target_frame` perceptual color transfer with optional temporal decay (fixes seam color pops)
- `H3ChainNormalize` contrast-normalized Laplacian energy clamping (prevents multi-hop over-sharpening)
- Seamless chunk concatenation with optional micro-blend transitions

Runs with NumPy + Pillow when available (Wan2GP runtime) and provides clean `ffmpeg` +
pure-Python fallbacks so offline tests and minimal Python environments run identically.
"""

from __future__ import annotations

import math
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .media_utils import (
    probe_has_audio_stream,
    probe_video_dimensions,
    probe_video_duration,
    probe_video_fps,
    probe_video_frames,
)


def default_seam_settings() -> dict[str, Any]:
    return {
        "overlap_frames": 0,
        "color_match": True,
        "color_match_strength": 1.0,
        "color_match_decay": 0.0,
        "texture_clamp": True,
        "texture_clamp_strength": 0.85,
        "micro_blend_frames": 0,
    }


def normalize_seam_settings(raw: dict | None) -> dict[str, Any]:
    base = default_seam_settings()
    if not isinstance(raw, dict):
        return base
    try:
        base["overlap_frames"] = max(0, min(65, int(raw.get("overlap_frames") or 0)))
    except (TypeError, ValueError):
        pass
    if "color_match" in raw:
        base["color_match"] = bool(raw.get("color_match"))
    for k, lo, hi in (
        ("color_match_strength", 0.0, 1.0),
        ("color_match_decay", 0.0, 1.0),
        ("texture_clamp_strength", 0.0, 1.0),
    ):
        if k in raw:
            try:
                base[k] = round(max(lo, min(hi, float(raw[k]))), 3)
            except (TypeError, ValueError):
                pass
    if "texture_clamp" in raw:
        base["texture_clamp"] = bool(raw.get("texture_clamp"))
    if "micro_blend_frames" in raw:
        try:
            base["micro_blend_frames"] = max(0, min(6, int(raw["micro_blend_frames"])))
        except (TypeError, ValueError):
            pass
    return base


def _parse_ppm_stream(data: bytes) -> list[tuple[int, int, bytes]]:
    """Parses one or more concatenated binary PPM (P6) frames from ffmpeg image2pipe."""
    frames: list[tuple[int, int, bytes]] = []
    idx, n = 0, len(data)
    while idx < n:
        tokens: list[bytes] = []
        while len(tokens) < 4 and idx < n:
            while idx < n and data[idx] in b" \t\r\n":
                idx += 1
            if idx < n and data[idx] == ord("#"):
                while idx < n and data[idx] != ord("\n"):
                    idx += 1
                continue
            start = idx
            while idx < n and data[idx] not in b" \t\r\n#":
                idx += 1
            if idx > start:
                tokens.append(data[start:idx])
        if len(tokens) < 4 or tokens[0] != b"P6":
            break
        try:
            w, h = int(tokens[1]), int(tokens[2])
        except ValueError:
            break
        pix_start = idx + 1
        pix_end = pix_start + w * h * 3
        if w <= 0 or h <= 0 or pix_end > n:
            break
        frames.append((w, h, data[pix_start:pix_end]))
        idx = pix_end
    return frames


def decode_clip_frames_ppm(
    ffmpeg: Path,
    clip_path: Path,
    start_frame: int = 0,
    end_frame_inclusive: int | None = None,
    scale_wh: tuple[int, int] | None = None,
) -> list[tuple[int, int, bytes]]:
    """Reads [start_frame .. end_frame_inclusive] from a video in one ffmpeg PPM pipe call."""
    if not clip_path.is_file():
        return []
    vf_parts: list[str] = []
    if end_frame_inclusive is not None:
        s0 = max(0, int(start_frame))
        e0 = max(s0, int(end_frame_inclusive))
        vf_parts.append(f"trim=start_frame={s0}:end_frame={e0 + 1},setpts=PTS-STARTPTS")
    elif start_frame > 0:
        vf_parts.append(f"trim=start_frame={int(start_frame)},setpts=PTS-STARTPTS")
    if scale_wh:
        vf_parts.append(f"scale={int(scale_wh[0])}:{int(scale_wh[1])}:flags=bilinear")
    cmd = [str(ffmpeg), "-v", "error", "-i", str(clip_path)]
    if vf_parts:
        cmd.extend(["-vf", ",".join(vf_parts)])
    if end_frame_inclusive is not None:
        cmd.extend(["-frames:v", str(max(1, int(end_frame_inclusive) - max(0, int(start_frame)) + 1))])
    cmd.extend(["-f", "image2pipe", "-vcodec", "ppm", "-"])
    res = subprocess.run(cmd, capture_output=True)
    if res.returncode != 0 or not res.stdout:
        return []
    return _parse_ppm_stream(res.stdout)


def extract_lossless_tail(
    ffmpeg: Path,
    src_clip: Path,
    tail_frames: int,
    out_path: Path,
    max_end_frame: int | None = None,
) -> Path | None:
    """Extracts exact last `tail_frames` frames (optionally capped at `max_end_frame`) into a lossless CRF-0 H.264 file."""
    if not src_clip.is_file() or tail_frames <= 0:
        return None
    n_tot = int(probe_video_frames(ffmpeg, src_clip) or 0)
    if n_tot <= 0:
        dur = float(probe_video_duration(ffmpeg, src_clip) or 0.0)
        fps = float(probe_video_fps(ffmpeg, src_clip) or 24.0)
        n_tot = max(1, int(round(dur * fps)))
    eff_tot = min(n_tot, int(max_end_frame)) if (max_end_frame is not None and int(max_end_frame) > 0) else n_tot
    n_take = min(int(tail_frames), max(1, eff_tot))
    start_idx = max(0, eff_tot - n_take)
    fps_val = float(probe_video_fps(ffmpeg, src_clip) or 24.0)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_path.with_name(f".tmp_{os.getpid()}_{out_path.name}")
    vf = f"trim=start_frame={start_idx}:end_frame={eff_tot},setpts=PTS-STARTPTS"
    if n_take < int(tail_frames):
        pad_n = int(tail_frames) - n_take
        vf = f"{vf},tpad=start_mode=clone:start={pad_n}"
    vf = f"{vf},fps={fps_val:.4f},format=yuv420p"

    cmd = [
        str(ffmpeg), "-y", "-v", "error", "-i", str(src_clip),
        "-vf", vf, "-frames:v", str(int(tail_frames)),
        "-an", "-c:v", "libx264", "-crf", "0", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        str(tmp_out),
    ]
    res = subprocess.run(cmd, capture_output=True)
    if res.returncode != 0 or not tmp_out.is_file() or tmp_out.stat().st_size < 500:
        tmp_out.unlink(missing_ok=True)
        return None
    tmp_out.replace(out_path)
    return out_path


def _frame_mad(a: bytes, b: bytes) -> float:
    if not a or len(a) != len(b):
        return 999.0
    try:
        import numpy as np

        va = np.frombuffer(a, dtype=np.uint8).astype(np.int16)
        vb = np.frombuffer(b, dtype=np.uint8).astype(np.int16)
        return float(np.mean(np.abs(va - vb)))
    except ImportError:
        step = max(1, len(a) // 2400)
        diffs = [abs(a[i] - b[i]) for i in range(0, len(a), step)]
        return sum(diffs) / max(1, len(diffs))


def strip_overlap_with_pin(
    ffmpeg: Path,
    raw_clip: Path,
    expected_overlap: int,
    out_clip: Path,
    ref_tail_clip: Path | None = None,
    max_frames: int | None = None,
    keep_audio: bool = True,
) -> tuple[Path, int]:
    """Strips prepended continuation overlap using `refresh_pin` frame correlation and optional frame cap."""
    n_tot = int(probe_video_frames(ffmpeg, raw_clip) or 0)
    fps = float(probe_video_fps(ffmpeg, raw_clip) or 24.0)
    strip_frames = max(0, int(expected_overlap))
    cap_f = int(max_frames) if (max_frames is not None and int(max_frames) > 0) else None

    needs_trim_cap = bool(cap_f and (n_tot - strip_frames) > cap_f)
    if (strip_frames <= 0 and not needs_trim_cap) or (strip_frames > 0 and n_tot <= strip_frames + 1):
        out_clip.parent.mkdir(parents=True, exist_ok=True)
        if raw_clip.resolve() != out_clip.resolve():
            shutil.copy2(str(raw_clip), str(out_clip))
        return out_clip, 0

    if strip_frames > 0 and ref_tail_clip and ref_tail_clip.is_file():
        tail_n = int(probe_video_frames(ffmpeg, ref_tail_clip) or 0)
        ref_frames = decode_clip_frames_ppm(
            ffmpeg, ref_tail_clip, max(0, tail_n - 1), max(0, tail_n - 1), scale_wh=(160, 90)
        )
        if ref_frames:
            s_lo = max(0, strip_frames - 3)
            s_hi = min(n_tot - 2, strip_frames + 2)
            cand_frames = decode_clip_frames_ppm(ffmpeg, raw_clip, s_lo, s_hi, scale_wh=(160, 90))
            if cand_frames:
                ref_bytes = ref_frames[-1][2]
                scored = [(s_lo + idx, _frame_mad(ref_bytes, frm[2])) for idx, frm in enumerate(cand_frames)]
                best_idx, best_mad = min(scored, key=lambda x: x[1])
                if best_mad <= 38.0:
                    strip_frames = best_idx + 1

    needs_trim_cap = bool(cap_f and (n_tot - strip_frames) > cap_f)
    out_clip.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = out_clip.with_name(f".tmp_{os.getpid()}_{out_clip.name}")
    has_audio = bool(keep_audio) and probe_has_audio_stream(ffmpeg, raw_clip)
    vf = f"trim=start_frame={strip_frames}" + (f":end_frame={strip_frames + cap_f}" if needs_trim_cap else "") + ",setpts=PTS-STARTPTS"
    cmd = [str(ffmpeg), "-y", "-v", "error", "-i", str(raw_clip), "-vf", vf]
    if has_audio:
        t_off = strip_frames / max(1.0, fps)
        af = f"atrim=start={t_off:.6f}" + (f":end={t_off + (cap_f / max(1.0, fps)):.6f}" if needs_trim_cap else "") + ",asetpts=PTS-STARTPTS"
        cmd.extend(["-af", af, "-c:a", "aac", "-b:a", "192k"])
    else:
        cmd.append("-an")
    cmd.extend([
        "-c:v", "libx264", "-crf", "12", "-preset", "fast", "-pix_fmt", "yuv420p",
        str(tmp_out),
    ])
    res = subprocess.run(cmd, capture_output=True)
    if res.returncode != 0 or not tmp_out.is_file() or tmp_out.stat().st_size < 1000:
        tmp_out.unlink(missing_ok=True)
        shutil.copy2(str(raw_clip), str(out_clip))
        return out_clip, 0
    tmp_out.replace(out_clip)
    return out_clip, strip_frames


def _luma_laplacian_energy(w: int, h: int, raw: bytes) -> float:
    """Computes contrast-normalized Laplacian energy `mean(|lap(Y)|) / std(Y)`."""
    try:
        import numpy as np

        arr = np.frombuffer(raw, dtype=np.uint8).reshape((h, w, 3)).astype(np.float32)
        y = 0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]
        if h < 3 or w < 3:
            return 0.0
        lap = np.abs(4.0 * y[1:-1, 1:-1] - (y[:-2, 1:-1] + y[2:, 1:-1] + y[1:-1, :-2] + y[1:-1, 2:]))
        std_y = float(np.std(y)) + 1e-3
        return float(np.mean(lap)) / std_y
    except ImportError:
        if h < 4 or w < 4:
            return 0.0
        step_x = max(1, w // 120)
        step_y = max(1, h // 90)
        vals: list[float] = []
        laps: list[float] = []
        def _y(px: int, py: int) -> float:
            o = (py * w + px) * 3
            return 0.299 * raw[o] + 0.587 * raw[o + 1] + 0.114 * raw[o + 2]
        for py in range(1, h - 1, step_y):
            for px in range(1, w - 1, step_x):
                c = _y(px, py)
                vals.append(c)
                laps.append(abs(4.0 * c - (_y(px - 1, py) + _y(px + 1, py) + _y(px, py - 1) + _y(px, py + 1))))
        if not vals:
            return 0.0
        mu = sum(vals) / len(vals)
        std_y = math.sqrt(sum((v - mu) ** 2 for v in vals) / len(vals)) + 1e-3
        return (sum(laps) / len(laps)) / std_y


def measure_laplacian_texture_energy(ffmpeg: Path, clip_path: Path) -> float:
    """Measures average contrast-normalized texture energy across up to 3 frames."""
    n_tot = int(probe_video_frames(ffmpeg, clip_path) or 0)
    if n_tot <= 0:
        return 0.0
    dims = probe_video_dimensions(ffmpeg, clip_path) or (640, 360)
    sw = min(480, dims[0])
    sh = max(48, int(round(dims[1] * (sw / max(1, dims[0])))) // 2 * 2)
    sample_idx = sorted({0, max(0, n_tot // 2), max(0, n_tot - 1)})
    energies: list[float] = []
    for idx in sample_idx:
        frms = decode_clip_frames_ppm(ffmpeg, clip_path, idx, idx, scale_wh=(sw, sh))
        if frms:
            w, h, raw = frms[0]
            e = _luma_laplacian_energy(w, h, raw)
            if e > 0:
                energies.append(e)
    return round(sum(energies) / len(energies), 5) if energies else 0.0


def compute_color_match_params(
    ref_rgb: tuple[int, int, bytes],
    src_rgb: tuple[int, int, bytes],
) -> dict[str, tuple[float, float, float]]:
    """Computes clamped affine RGB mean/std transfer `(gains, biases)` matching src -> ref."""
    def _stats(w: int, h: int, raw: bytes) -> tuple[list[float], list[float]]:
        try:
            import numpy as np

            arr = np.frombuffer(raw, dtype=np.uint8).reshape((h, w, 3)).astype(np.float32)
            return arr.mean(axis=(0, 1)).tolist(), arr.std(axis=(0, 1)).tolist()
        except ImportError:
            step = max(3, ((w * h) // 3200) * 3)
            sums = [0.0, 0.0, 0.0]
            sq = [0.0, 0.0, 0.0]
            cnt = 0
            for i in range(0, len(raw) - 2, step):
                r, g, b = raw[i], raw[i + 1], raw[i + 2]
                sums[0] += r; sums[1] += g; sums[2] += b
                sq[0] += r * r; sq[1] += g * g; sq[2] += b * b
                cnt += 1
            cnt = max(1, cnt)
            means = [s / cnt for s in sums]
            stds = [math.sqrt(max(0.0, q / cnt - m * m)) for q, m in zip(sq, means)]
            return means, stds

    r_mu, r_sd = _stats(*ref_rgb)
    s_mu, s_sd = _stats(*src_rgb)
    gains: list[float] = []
    biases: list[float] = []
    for c in range(3):
        g = max(0.75, min(1.35, r_sd[c] / max(6.0, s_sd[c])))
        b = max(-36.0, min(36.0, r_mu[c] - g * s_mu[c]))
        gains.append(round(g, 4))
        biases.append(round(b, 3))
    return {"gains": tuple(gains), "biases": tuple(biases)}  # type: ignore[return-value]


def _clamp_box_blur_3x3(arr):
    import numpy as np

    p = np.pad(arr, ((1, 1), (1, 1), (0, 0)), mode="edge")
    return (
        p[:-2, :-2] + p[:-2, 1:-1] + p[:-2, 2:]
        + p[1:-1, :-2] + p[1:-1, 1:-1] + p[1:-1, 2:]
        + p[2:, :-2] + p[2:, 1:-1] + p[2:, 2:]
    ) / 9.0


def _normalize_clip_numpy(
    ffmpeg: Path,
    src_clip: Path,
    out_clip: Path,
    gains: tuple[float, float, float] | None,
    biases: tuple[float, float, float] | None,
    c_strength: float,
    c_decay: float,
    tex_alpha: float,
) -> bool:
    import numpy as np

    dims = probe_video_dimensions(ffmpeg, src_clip)
    if not dims:
        return False
    w, h = dims
    fps = float(probe_video_fps(ffmpeg, src_clip) or 24.0)
    n_tot = max(1, int(probe_video_frames(ffmpeg, src_clip) or 1))
    frame_bytes = w * h * 3

    dec_cmd = [str(ffmpeg), "-v", "error", "-i", str(src_clip), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    tmp_out = out_clip.with_name(f".tmp_{os.getpid()}_{out_clip.name}")
    has_audio = probe_has_audio_stream(ffmpeg, src_clip)
    enc_cmd = [
        str(ffmpeg), "-y", "-v", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", f"{fps:.4f}", "-i", "-",
    ]
    if has_audio:
        enc_cmd.extend(["-i", str(src_clip), "-map", "0:v:0", "-map", "1:a:0", "-c:a", "copy"])
    else:
        enc_cmd.append("-an")
    enc_cmd.extend(["-c:v", "libx264", "-crf", "14", "-preset", "fast", "-pix_fmt", "yuv420p", str(tmp_out)])

    with (
        subprocess.Popen(dec_cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as dec,
        subprocess.Popen(enc_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as enc,
    ):
        try:
            idx = 0
            g_vec = np.array(gains or (1.0, 1.0, 1.0), dtype=np.float32)
            b_vec = np.array(biases or (0.0, 0.0, 0.0), dtype=np.float32)
            while True:
                raw = dec.stdout.read(frame_bytes) if dec.stdout else b""
                if not raw or len(raw) < frame_bytes:
                    break
                arr = np.frombuffer(raw, dtype=np.uint8).reshape((h, w, 3)).astype(np.float32)
                if tex_alpha > 0.01:
                    low = _clamp_box_blur_3x3(arr)
                    arr = low + (1.0 - tex_alpha) * (arr - low)
                if gains is not None and biases is not None and c_strength > 0.0:
                    t_frac = (idx / max(1, n_tot - 1)) if n_tot > 1 else 0.0
                    s_t = c_strength * max(0.0, 1.0 - c_decay * t_frac)
                    matched = arr * g_vec + b_vec
                    arr = arr * (1.0 - s_t) + matched * s_t
                out_bytes = np.clip(arr, 0.0, 255.0).astype(np.uint8).tobytes()
                if enc.stdin:
                    enc.stdin.write(out_bytes)
                idx += 1
        finally:
            if dec.stdout:
                try:
                    dec.stdout.close()
                except Exception:
                    pass
            if enc.stdin:
                try:
                    enc.stdin.close()
                except Exception:
                    pass
            dec.wait(timeout=120)
            enc.wait(timeout=120)
    ok = enc.returncode == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 500
    if ok:
        tmp_out.replace(out_clip)
    else:
        tmp_out.unlink(missing_ok=True)
    return ok


def _normalize_clip_ffmpeg_fallback(
    ffmpeg: Path,
    src_clip: Path,
    out_clip: Path,
    gains: tuple[float, float, float] | None,
    biases: tuple[float, float, float] | None,
    c_strength: float,
    tex_alpha: float,
) -> bool:
    vf_parts: list[str] = []
    if gains is not None and biases is not None and c_strength > 0.0:
        exprs = []
        for ch, g, b in zip(("r", "g", "b"), gains, biases):
            eg = 1.0 + (g - 1.0) * c_strength
            eb = b * c_strength
            exprs.append(f"{ch}='clip(val*{eg:.4f}+({eb:.3f}),0,255)'")
        vf_parts.append("lutrgb=" + ":".join(exprs))
    if tex_alpha > 0.01:
        blur_amt = min(0.85, tex_alpha * 1.4)
        vf_parts.append(f"unsharp=3:3:-{blur_amt:.3f}:3:3:0.0")
    if not vf_parts:
        shutil.copy2(str(src_clip), str(out_clip))
        return True
    tmp_out = out_clip.with_name(f".tmp_{os.getpid()}_{out_clip.name}")
    has_audio = probe_has_audio_stream(ffmpeg, src_clip)
    cmd = [str(ffmpeg), "-y", "-v", "error", "-i", str(src_clip), "-vf", ",".join(vf_parts)]
    cmd.extend(["-c:a", "copy"] if has_audio else ["-an"])
    cmd.extend(["-c:v", "libx264", "-crf", "14", "-preset", "fast", "-pix_fmt", "yuv420p", str(tmp_out)])
    res = subprocess.run(cmd, capture_output=True)
    ok = res.returncode == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 500
    if ok:
        tmp_out.replace(out_clip)
    else:
        tmp_out.unlink(missing_ok=True)
    return ok


def normalize_chunk_against_predecessor(
    ffmpeg: Path,
    src_clip: Path,
    out_clip: Path,
    prev_final_clip: Path | None,
    baseline_texture_energy: float | None = None,
    seam_settings: dict | None = None,
) -> Path:
    """Applies `target_frame` color matching & `H3ChainNormalize` texture clamping to `src_clip`."""
    cfg = normalize_seam_settings(seam_settings)
    out_clip.parent.mkdir(parents=True, exist_ok=True)

    gains = biases = None
    c_strength = float(cfg["color_match_strength"]) if cfg["color_match"] else 0.0
    c_decay = float(cfg["color_match_decay"])
    if prev_final_clip and prev_final_clip.is_file() and c_strength > 0.0:
        prev_n = int(probe_video_frames(ffmpeg, prev_final_clip) or 1)
        prev_frm = decode_clip_frames_ppm(ffmpeg, prev_final_clip, max(0, prev_n - 1), max(0, prev_n - 1))
        src_frm = decode_clip_frames_ppm(ffmpeg, src_clip, 0, 0)
        if prev_frm and src_frm and prev_frm[0][:2] == src_frm[0][:2]:
            cm = compute_color_match_params(prev_frm[0], src_frm[0])
            gains, biases = cm["gains"], cm["biases"]

    tex_alpha = 0.0
    if cfg["texture_clamp"] and baseline_texture_energy and baseline_texture_energy > 0.0 and float(cfg["texture_clamp_strength"]) > 0.0:
        cur_e = measure_laplacian_texture_energy(ffmpeg, src_clip)
        if cur_e > baseline_texture_energy * 1.08:
            ratio_over = max(0.0, 1.0 - (baseline_texture_energy / max(1e-5, cur_e)))
            tex_alpha = min(0.45, ratio_over * float(cfg["texture_clamp_strength"]))

    if gains is None and tex_alpha <= 0.01:
        if src_clip.resolve() != out_clip.resolve():
            shutil.copy2(str(src_clip), str(out_clip))
        return out_clip

    try:
        import numpy as _np  # noqa: F401

        if _normalize_clip_numpy(ffmpeg, src_clip, out_clip, gains, biases, c_strength, c_decay, tex_alpha):
            return out_clip
    except ImportError:
        pass
    except Exception:
        pass

    if _normalize_clip_ffmpeg_fallback(ffmpeg, src_clip, out_clip, gains, biases, c_strength, tex_alpha):
        return out_clip
    if src_clip.resolve() != out_clip.resolve():
        shutil.copy2(str(src_clip), str(out_clip))
    return out_clip


def resolve_chunk_anchors(
    ctx: Any,
    ch: dict,
    is_last: bool,
    scene_start: Path,
    scene_end: Path | None,
) -> tuple[Path, Path | None, bool]:
    """Resolves optional per-chunk `anchor` (fresh shot cut) and `anchor_end` (guided end frame)."""
    raw_a = str(ch.get("anchor") or "").strip()
    if raw_a:
        _, ch_start = ctx.resolve_anchor_path(raw_a)
        force_cut = True
    else:
        ch_start, force_cut = scene_start, False
    raw_ae = str(ch.get("anchor_end") or "").strip()
    if raw_ae:
        _, ch_end = ctx.resolve_anchor_path(raw_ae)
    else:
        ch_end = scene_end if is_last else None
    return ch_start, ch_end, force_cut


def stitch_seamless_chunks(
    ffmpeg: Path,
    chunk_clips: list[Path],
    out_mp4: Path,
    seam_settings: dict | None = None,
    fps: float = 24.0,
    audio_path: Path | None = None,
    log_prefix: str = "    ",
    cut_indices: set[int] | None = None,
    pre_normalized_clips: list[Path] | None = None,
) -> bool:
    """Sequentially normalizes and stitches ordered raw chunks into `out_mp4`."""
    valid = [Path(c) for c in chunk_clips if Path(c).is_file() and Path(c).stat().st_size > 1000]
    if not valid:
        return False
    cfg = normalize_seam_settings(seam_settings)
    cuts = set(cut_indices or ())
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = out_mp4.parent / f".stitch_tmp_{os.getpid()}"
    tmp_dir.mkdir(parents=True, exist_ok=True)

    try:
        if pre_normalized_clips is not None and len(pre_normalized_clips) == len(valid):
            norm_clips = [Path(p) for p in pre_normalized_clips]
        elif len(valid) == 1:
            norm_clips = [valid[0]]
        else:
            baseline_e = measure_laplacian_texture_energy(ffmpeg, valid[0]) if cfg["texture_clamp"] else 0.0
            norm_clips = [valid[0]]
            for idx, ck in enumerate(valid[1:], 2):
                if idx in cuts:
                    norm_clips.append(ck)
                    if cfg["texture_clamp"]:
                        baseline_e = measure_laplacian_texture_energy(ffmpeg, ck)
                    continue
                norm_dst = tmp_dir / f"norm_{idx:02d}_{ck.name}"
                norm_clips.append(
                    normalize_chunk_against_predecessor(
                        ffmpeg,
                        ck,
                        norm_dst,
                        prev_final_clip=norm_clips[-1],
                        baseline_texture_energy=baseline_e,
                        seam_settings=cfg,
                    )
                )

        concat_txt = tmp_dir / "chunks_concat.txt"
        concat_txt.write_text(
            "\n".join(f"file '{p.resolve().as_posix()}'" for p in norm_clips),
            encoding="utf-8",
        )
        tmp_out = out_mp4.with_name(f".tmp_{os.getpid()}_{out_mp4.name}")
        blend_f = int(cfg["micro_blend_frames"])

        has_ext_audio = bool(audio_path and Path(audio_path).is_file() and Path(audio_path).stat().st_size > 100)
        if blend_f > 0 and len(norm_clips) > 1:
            # Pad blend_f frames before each xfade so downstream chunks keep exact timeline timestamps (zero cumulative drift)
            cmd = [str(ffmpeg), "-y", "-v", "error"]
            for p in norm_clips:
                cmd.extend(["-i", str(p)])
            if has_ext_audio:
                cmd.extend(["-i", str(audio_path)])
            fps_f = max(1.0, float(fps))
            durs = [((int(nf) / fps_f) if (nf := probe_video_frames(ffmpeg, p)) else float(probe_video_duration(ffmpeg, p) or 2.0)) for p in norm_clips]
            fade_dur = min(0.25, blend_f / fps_f)
            fc_parts: list[str] = []
            prev_lbl = "[0:v]"
            acc_dur = durs[0]
            for i in range(1, len(norm_clips)):
                pad_lbl = f"[vp{i}]"
                fc_parts.append(f"{prev_lbl}tpad=stop_mode=clone:stop={blend_f}{pad_lbl}")
                out_lbl = "[vout]" if (i == len(norm_clips) - 1) else f"[vx{i}]"
                fc_parts.append(f"{pad_lbl}[{i}:v]xfade=transition=fade:duration={fade_dur:.4f}:offset={acc_dur:.4f}{out_lbl}")
                prev_lbl = out_lbl
                acc_dur += durs[i]
            cmd.extend(["-filter_complex", ";".join(fc_parts), "-map", "[vout]"])
            if has_ext_audio:
                cmd.extend(["-map", f"{len(norm_clips)}:a:0", "-c:a", "aac", "-b:a", "192k", "-shortest"])
            else:
                cmd.append("-an")
        else:
            cmd = [str(ffmpeg), "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(concat_txt)]
            if has_ext_audio:
                cmd.extend(["-i", str(audio_path), "-map", "0:v:0", "-map", "1:a:0", "-c:a", "aac", "-b:a", "192k", "-shortest"])
            else:
                cmd.extend(["-map", "0:v:0", "-c:a", "aac", "-b:a", "192k", "-map", "0:a?"])

        cmd.extend(["-r", f"{float(fps):.4f}", "-c:v", "libx264", "-crf", "14", "-preset", "fast", "-pix_fmt", "yuv420p", str(tmp_out)])
        res = subprocess.run(cmd, capture_output=True)
        if res.returncode != 0 or not tmp_out.is_file() or tmp_out.stat().st_size < 1000:
            tmp_out.unlink(missing_ok=True)
            print(f"{log_prefix}[SeamStitch Error] ffmpeg failed: {res.stderr.decode(errors='replace')[:300]}", flush=True)
            return False
        tmp_out.replace(out_mp4)
        return True
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def apply_scene_color_discipline(
    ffmpeg: Path,
    out_mp4: Path,
    filters_cfg: dict | None,
    fps: float = 24.0,
) -> bool:
    """Enforces deterministic monochrome (`hue=s=0`) or single-aperture CRT selective color (`selective_color_crt`)."""
    if not isinstance(filters_cfg, dict) or not out_mp4.is_file():
        return False
    is_mono = bool(filters_cfg.get("monochrome") or filters_cfg.get("greyscale"))
    crt_cfg = filters_cfg.get("selective_color_crt")
    if not is_mono and not crt_cfg:
        return False

    tmp_out = out_mp4.with_name(f".colordisc_{os.getpid()}_{out_mp4.name}")
    try:
        if is_mono:
            cmd = [
                str(ffmpeg), "-y", "-v", "error", "-i", str(out_mp4),
                "-map_metadata", "0", "-vf", "hue=s=0",
                "-c:v", "libx264", "-crf", "14", "-preset", "fast", "-pix_fmt", "yuv420p",
                "-c:a", "copy", str(tmp_out),
            ]
            res = subprocess.run(cmd, capture_output=True)
            if res.returncode == 0 and tmp_out.is_file() and tmp_out.stat().st_size > 1000:
                tmp_out.replace(out_mp4)
                return True
            tmp_out.unlink(missing_ok=True)
            return False

        import cv2
        import numpy as np

        cfg_d = crt_cfg if isinstance(crt_cfg, dict) else {}
        start_sec = float(cfg_d.get("start_sec", 4.25))
        start_f = max(0, round(start_sec * max(1.0, float(fps))))

        cap = cv2.VideoCapture(str(out_mp4))
        W = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        H = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        src_fps = float(cap.get(cv2.CAP_PROP_FPS) or fps or 24.0)
        if W <= 0 or H <= 0:
            cap.release()
            return False

        tmp_raw_v = out_mp4.with_name(f".crt_vid_{os.getpid()}_{out_mp4.name}")
        proc = subprocess.Popen(
            [
                str(ffmpeg), "-y", "-v", "error",
                "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{W}x{H}", "-r", f"{src_fps:.4f}", "-i", "-",
                "-i", str(out_mp4), "-map_metadata", "1",
                "-map", "0:v:0", "-map", "1:a?",
                "-c:v", "libx264", "-crf", "14", "-preset", "fast", "-pix_fmt", "yuv420p",
                "-c:a", "copy", str(tmp_raw_v),
            ],
            stdin=subprocess.PIPE,
        )
        k_close = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9))
        k_dil = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
        prev_center = (W * 0.5, H * 0.48)
        fi = 0
        while True:
            ok, bgr = cap.read()
            if not ok:
                break
            if fi >= start_f:
                hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
                cand = ((hsv[:, :, 2] > 95) & (hsv[:, :, 1] > 22) & (hsv[:, :, 0] >= 10) & (hsv[:, :, 0] <= 135)).astype(np.uint8)
                closed = cv2.morphologyEx(cand, cv2.MORPH_CLOSE, k_close)
                num_lbl, labels, stats, centroids = cv2.connectedComponentsWithStats(closed, connectivity=8)
                best_lbl, best_score = -1, -1.0
                for lbl in range(1, num_lbl):
                    area = stats[lbl, cv2.CC_STAT_AREA]
                    if area < (W * H * 0.012):
                        continue
                    cx, cy = centroids[lbl]
                    dist = ((cx - prev_center[0]) ** 2 + (cy - prev_center[1]) ** 2) ** 0.5
                    sc_val = area - dist * 120.0
                    if sc_val > best_score:
                        best_score, best_lbl = sc_val, lbl
                mask = np.zeros((H, W), dtype=np.uint8)
                if best_lbl > 0:
                    comp = (labels == best_lbl).astype(np.uint8) * 255
                    cnts, _ = cv2.findContours(comp, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
                    cv2.drawContours(mask, cnts, -1, 255, thickness=cv2.FILLED)
                    mask = cv2.dilate(mask, k_dil)
                    prev_center = tuple(centroids[best_lbl])
                alpha = cv2.GaussianBlur(mask.astype(np.float32) / 255.0, (7, 7), 1.8)[:, :, None]
                gray = cv2.cvtColor(cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY), cv2.COLOR_GRAY2BGR)
                bgr = (bgr.astype(np.float32) * alpha + gray.astype(np.float32) * (1.0 - alpha)).astype(np.uint8)
            if proc.stdin:
                proc.stdin.write(bgr.tobytes())
            fi += 1
        cap.release()
        if proc.stdin:
            proc.stdin.close()
        rc = proc.wait()
        if rc == 0 and tmp_raw_v.is_file() and tmp_raw_v.stat().st_size > 1000:
            tmp_raw_v.replace(out_mp4)
            return True
        tmp_raw_v.unlink(missing_ok=True)
        return False
    except ImportError:
        return False
    finally:
        tmp_out.unlink(missing_ok=True)
