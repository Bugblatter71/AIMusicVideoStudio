"""Stage 3 master muxing helpers: concat stream-copy probing and progress-piped FFmpeg execution."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

_ORIG_SUBPROCESS_RUN = subprocess.run


def emit_stitch_progress(pct: int, phase: str, detail: str = "", current: int = 0, total: int = 0) -> None:
    payload = {"pct": max(0, min(100, int(pct))), "phase": phase, "detail": detail, "current": current, "total": total}
    print(f"[MASTER_STITCH_PROGRESS] {json.dumps(payload)}", flush=True)


def run_ffmpeg_checked(cmd: list[str], step_desc: str, log_prefix: str = "", run_fn=None) -> bool:
    runner = run_fn or subprocess.run
    proc = runner(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
    rc = 0 if proc is None else getattr(proc, "returncode", 0)
    if rc == 0:
        return True
    out_txt = getattr(proc, "stdout", "") or ""
    lines = [ln.strip() for ln in out_txt.splitlines() if ln.strip()]
    tail = " | ".join(lines[-8:])[:500] if lines else f"exit code {rc}"
    print(f"{log_prefix}[Error] [MASTER_STITCH_FAILED] FFmpeg {step_desc} failed (exit {rc}): {tail}", flush=True)
    return False


def _run_mux_with_progress(
    cmd: list[str],
    step_desc: str,
    total_dur_s: float,
    phase: str,
    detail: str,
    current: int,
    total: int,
    log_prefix: str = "",
    run_fn=None,
    base_pct: int = 82,
    end_pct: int = 95,
) -> bool:
    """Runs FFmpeg muxing while streaming live `82%..95%` progress via `-progress pipe:1`."""
    runner = run_fn or subprocess.run
    if runner is not _ORIG_SUBPROCESS_RUN:
        return run_ffmpeg_checked(cmd, step_desc, log_prefix=log_prefix, run_fn=runner)
    prog_cmd = [*cmd[:-1], "-progress", "pipe:1", "-nostats", cmd[-1]]
    tail_lines: list[str] = []
    last_pct = base_pct
    last_emit = time.monotonic()
    denom = max(0.1, float(total_dur_s or 0.0))
    with subprocess.Popen(
        prog_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", bufsize=1
    ) as proc:
        try:
            if proc.stdout:
                for raw_ln in proc.stdout:
                    ln = raw_ln.strip()
                    if not ln:
                        continue
                    if ln.startswith("out_time_us=") or ln.startswith("out_time_ms="):
                        try:
                            us = int(ln.split("=", 1)[1])
                            pct = base_pct + int(min(1.0, max(0.0, (us / 1_000_000.0) / denom)) * (end_pct - base_pct))
                            now = time.monotonic()
                            if pct > last_pct and (now - last_emit >= 0.25 or pct >= end_pct):
                                last_pct, last_emit = pct, now
                                emit_stitch_progress(pct, phase, detail, current, total)
                        except ValueError:
                            pass
                    elif "=" not in ln:
                        tail_lines.append(ln)
                        if len(tail_lines) > 12:
                            tail_lines.pop(0)
        finally:
            if proc.stdout:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
        rc = proc.wait()
    if rc == 0:
        return True
    tail = " | ".join(tail_lines[-8:])[:500] if tail_lines else f"exit code {rc}"
    print(f"{log_prefix}[Error] [MASTER_STITCH_FAILED] FFmpeg {step_desc} failed (exit {rc}): {tail}", flush=True)
    return False


def probe_stream_copy_sig(ffmpeg: Path, mp4: Path) -> list | None:
    ffprobe = ffmpeg.with_name("ffprobe" + ffmpeg.suffix) if ffmpeg else Path("ffprobe")
    if not ffprobe.exists():
        ffprobe = Path("ffprobe")
    try:
        out = subprocess.run(
            [
                str(ffprobe), "-v", "quiet", "-select_streams", "v:0",
                "-show_entries", "stream=codec_name,profile,width,height,pix_fmt,color_range,r_frame_rate,sample_aspect_ratio,time_base,refs",
                "-of", "json", str(mp4),
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )
        streams = json.loads(out.stdout or "{}").get("streams") or []
        if not streams:
            return None
        s = streams[0]
        return [
            str(s.get("codec_name") or ""), str(s.get("profile") or ""),
            int(s.get("width") or 0), int(s.get("height") or 0),
            str(s.get("pix_fmt") or ""), str(s.get("color_range") or ""),
            str(s.get("r_frame_rate") or ""), str(s.get("sample_aspect_ratio") or "1:1"),
            str(s.get("time_base") or ""), int(s.get("refs") or 0),
        ]
    except Exception:
        return None


def can_stream_copy_concat(
    ffmpeg: Path, trimmed_dir: Path, segment_paths: list[Path],
    target_dims: tuple[int, int], target_fps: float, run_fn=None,
) -> bool:
    """Returns True when every segment shares an identical MP4-concat-safe H.264 stream signature."""
    if (run_fn or subprocess.run) is not _ORIG_SUBPROCESS_RUN or not segment_paths:
        return False
    cache_file = trimmed_dir / "trim_stream_sigs.json"
    try:
        raw_c = json.loads(cache_file.read_text(encoding="utf-8")) if cache_file.is_file() else {}
        cache = raw_c if isinstance(raw_c, dict) else {}
    except Exception:
        cache = {}
    ref_sig: list | None = None
    dirty = False
    ok = True
    seen: set[Path] = set()
    for p in segment_paths:
        if p in seen:
            continue
        seen.add(p)
        if not p.is_file() or p.stat().st_size < 300:
            ok = False; break
        mtime_ns = p.stat().st_mtime_ns
        cached = cache.get(p.name)
        if isinstance(cached, list) and len(cached) == 2 and cached[0] == mtime_ns and isinstance(cached[1], list):
            sig = cached[1]
        else:
            sig = probe_stream_copy_sig(ffmpeg, p)
            if sig is not None:
                cache[p.name] = [mtime_ns, sig]
                dirty = True
        if not sig or sig[0] != "h264" or (sig[2], sig[3]) != target_dims or sig[4] != "yuv420p" or sig[5] not in ("tv", "", "unknown"):
            ok = False; break
        cmp_sig = [*sig[:5], *sig[6:]]
        if ref_sig is None:
            try:
                num, den = (sig[6].split("/") + ["1"])[:2]
                fps_val = float(num) / max(1.0, float(den))
            except Exception:
                fps_val = 0.0
            if abs(fps_val - float(target_fps)) > 0.1:
                ok = False; break
            ref_sig = cmp_sig
        elif cmp_sig != ref_sig:
            ok = False; break
    if dirty:
        try:
            cache_file.write_text(json.dumps(cache, indent=2), encoding="utf-8")
        except Exception:
            pass
    return ok and ref_sig is not None


def mux_concat_master_with_progress(
    ffmpeg: Path, trimmed_dir: Path, concat_txt: Path, concat_paths: list[Path],
    audio_inputs: list[str], tmp_output: Path, target_dims: tuple[int, int],
    fps: float, total_dur: float, mux_detail: str, total_scenes: int,
    log_prefix: str = "", run_fn=None,
) -> bool:
    """Muxes concat segments + audio into `tmp_output`, using `-c:v copy` when safe with live 82%..95% progress."""
    if can_stream_copy_concat(ffmpeg, trimmed_dir, concat_paths, target_dims, float(fps), run_fn=run_fn):
        phase = "Muxing master video & audio (stream copy)"
        emit_stitch_progress(82, phase, mux_detail, total_scenes, total_scenes)
        if _run_mux_with_progress(
            [
                str(ffmpeg), "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt), *audio_inputs,
                "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-bsf:v", "h264_metadata=video_full_range_flag=0", "-c:a", "aac", "-b:a", "320k",
                "-movflags", "+faststart", "-t", f"{total_dur:.3f}", str(tmp_output),
            ],
            "master concat/mux (stream copy)", total_dur, phase, mux_detail, total_scenes, total_scenes,
            log_prefix=log_prefix, run_fn=run_fn,
        ):
            return True
        tmp_output.unlink(missing_ok=True)
        print(f"{log_prefix}[Info] Stream-copy concat unavailable for mixed segment streams; falling back to re-encode...", flush=True)

    phase = "Muxing master video & audio"
    emit_stitch_progress(82, phase, mux_detail, total_scenes, total_scenes)
    if _run_mux_with_progress(
        [
            str(ffmpeg), "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt), *audio_inputs,
            "-map", "0:v:0", "-map", "1:a:0", "-r", str(fps),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "16", "-color_range", "tv", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "320k", "-movflags", "+faststart", "-t", f"{total_dur:.3f}", str(tmp_output),
        ],
        "master concat/mux", total_dur, phase, mux_detail, total_scenes, total_scenes,
        log_prefix=log_prefix, run_fn=run_fn,
    ):
        return True
    tmp_output.unlink(missing_ok=True)
    return False
