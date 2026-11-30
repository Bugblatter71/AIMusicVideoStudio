"""Lightweight in-process & on-disk caches for Studio UI responsiveness."""

from __future__ import annotations

import array
import hashlib
import json
import shutil
import subprocess
import threading
import wave
from pathlib import Path
from typing import Any

from .project_paths import resolve_project_dirs, scan_project_audio_assets

_LOCK = threading.RLock()
_SHA_CACHE: dict[str, tuple[int, int, str]] = {}
_CALIB_CACHE: dict[tuple[Any, ...], tuple[int, int, float]] = {}
_BASELINE_CACHE: dict[str, tuple[tuple[int, ...], dict[str, Any]]] = {}
_STRIP_CACHE: dict[tuple[str, int, int, str, int, int], bool] = {}
_WAVEFORM_MEM_CACHE: dict[str, tuple[tuple[int, int, int], dict[str, Any]]] = {}


def _trim_dict(d: dict, limit: int) -> None:
    if len(d) > limit:
        for k in list(d.keys())[: len(d) - limit // 2]:
            d.pop(k, None)


def cached_file_sha256(path: Path) -> str:
    """Stat-keyed SHA-256 prefix (16 hex chars) matching media_utils._file_sha256."""
    try:
        st = path.stat()
    except OSError:
        return "missing"
    key = str(path)
    with _LOCK:
        hit = _SHA_CACHE.get(key)
        if hit and hit[0] == st.st_size and hit[1] == st.st_mtime_ns:
            return hit[2]
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1048576)
            if not chunk:
                break
            h.update(chunk)
    digest = h.hexdigest()[:16]
    with _LOCK:
        _SHA_CACHE[key] = (st.st_size, st.st_mtime_ns, digest)
        _trim_dict(_SHA_CACHE, 2048)
    return digest


def calibration_cache_get(manifest_path: Path, key_parts: tuple[Any, ...]) -> float | None:
    try:
        st = manifest_path.stat()
    except OSError:
        return None
    full_key = (str(manifest_path), *key_parts)
    with _LOCK:
        hit = _CALIB_CACHE.get(full_key)
        if hit and hit[0] == st.st_size and hit[1] == st.st_mtime_ns:
            return hit[2]
    return None


def calibration_cache_set(manifest_path: Path, key_parts: tuple[Any, ...], val: float) -> float:
    val_f = float(val)
    try:
        st = manifest_path.stat()
    except OSError:
        return val_f
    full_key = (str(manifest_path), *key_parts)
    with _LOCK:
        _CALIB_CACHE[full_key] = (st.st_size, st.st_mtime_ns, val_f)
        _trim_dict(_CALIB_CACHE, 512)
    return val_f


def _stat_pair(p: Path | None) -> tuple[int, int]:
    if not p:
        return (0, 0)
    try:
        st = p.stat()
        return (st.st_size, st.st_mtime_ns)
    except OSError:
        return (0, 0)


def baseline_seed_sig(proj_dir: Path, renders_dir: Path, config_file: Path | None, mf_path: Path) -> tuple[int, ...]:
    return (
        *_stat_pair(mf_path),
        *_stat_pair(config_file),
        *_stat_pair(renders_dir),
        *_stat_pair(renders_dir / "takes"),
        *_stat_pair(proj_dir / "work" / "jobs" / "state_hashes.json"),
    )


def baseline_seed_get(proj_dir: Path, sig: tuple[int, ...]) -> dict[str, Any] | None:
    with _LOCK:
        hit = _BASELINE_CACHE.get(str(proj_dir))
        if hit and hit[0] == sig:
            return hit[1]
    return None


def baseline_seed_set(proj_dir: Path, sig: tuple[int, ...], manifest: dict[str, Any]) -> None:
    with _LOCK:
        _BASELINE_CACHE[str(proj_dir)] = (sig, manifest)
        _trim_dict(_BASELINE_CACHE, 32)


def read_jpeg_dimensions(path: Path) -> tuple[int, int] | None:
    """Fast pure-Python JPEG width/height parser (reads SOF markers without spawning ffprobe)."""
    try:
        with open(path, "rb") as f:
            if f.read(2) != b"\xff\xd8":
                return None
            while True:
                b = f.read(1)
                if not b:
                    return None
                while b != b"\xff":
                    b = f.read(1)
                    if not b:
                        return None
                while b == b"\xff":
                    b = f.read(1)
                    if not b:
                        return None
                marker = b[0]
                if marker in (0xD8, 0xD9, 0x00) or (0xD0 <= marker <= 0xD7):
                    continue
                seg_len_b = f.read(2)
                if len(seg_len_b) < 2:
                    return None
                seg_len = int.from_bytes(seg_len_b, "big")
                if seg_len < 2:
                    return None
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    sof = f.read(5)
                    if len(sof) < 5:
                        return None
                    h = int.from_bytes(sof[1:3], "big")
                    w = int.from_bytes(sof[3:5], "big")
                    return (w, h) if w > 0 and h > 0 else None
                f.seek(seg_len - 2, 1)
    except OSError:
        return None


def strip_cache_is_valid(strip_file: Path, matched_clip: Path) -> bool | None:
    try:
        s_st = strip_file.stat()
        c_st = matched_clip.stat()
    except OSError:
        return None
    key = (str(strip_file), s_st.st_mtime_ns, s_st.st_size, str(matched_clip), c_st.st_mtime_ns, c_st.st_size)
    with _LOCK:
        return _STRIP_CACHE.get(key)


def strip_cache_mark(strip_file: Path, matched_clip: Path, ok: bool) -> None:
    try:
        s_st = strip_file.stat()
        c_st = matched_clip.stat()
    except OSError:
        return
    key = (str(strip_file), s_st.st_mtime_ns, s_st.st_size, str(matched_clip), c_st.st_mtime_ns, c_st.st_size)
    with _LOCK:
        _STRIP_CACHE[key] = ok
        _trim_dict(_STRIP_CACHE, 1024)


def _bin_pcm_s16le(raw_bytes: bytes, max_bins: int) -> list[list[float]]:
    if not raw_bytes:
        return []
    samples = array.array("h")
    usable = len(raw_bytes) - (len(raw_bytes) % 2)
    samples.frombytes(raw_bytes[:usable])
    n = len(samples)
    if n <= 0:
        return []
    bins = max(1, min(max_bins, n))
    peaks: list[list[float]] = []
    for i in range(bins):
        s_idx = (i * n) // bins
        e_idx = max(s_idx + 1, ((i + 1) * n) // bins)
        chunk = samples[s_idx:e_idx]
        lo = min(chunk) / 32768.0
        hi = max(chunk) / 32768.0
        peaks.append([round(lo, 3), round(hi, 3)])
    return peaks


def compute_audio_waveform_peaks(
    proj_dir: Path,
    cfg_data: dict[str, Any],
    workspace_root: Path,
    max_bins: int = 2000,
) -> dict[str, Any]:
    """Computes and caches lightweight timeline waveform min/max bins (~20 KB JSON vs full FLAC/WAV)."""
    pcfg = cfg_data.get("project", {}) if isinstance(cfg_data, dict) else {}
    audio_info = scan_project_audio_assets(proj_dir, cfg_data)
    avail = audio_info.get("audio_files") or []
    raw_name = str(pcfg.get("master_audio") or "")
    if raw_name.startswith("audio/"):
        raw_name = raw_name[6:]
    if not raw_name or (avail and raw_name not in avail):
        wanted_stem = Path(raw_name).stem.lower() if raw_name else ""
        raw_name = (
            next((f for f in avail if wanted_stem and Path(f).stem.lower() == wanted_stem), None)
            or next((f for f in avail if f.lower().startswith("master")), None)
            or (avail[0] if avail else raw_name)
        )
    audio_path = (proj_dir / "audio" / raw_name) if raw_name else None
    if audio_path is not None and not audio_path.is_file():
        alt = proj_dir / str(pcfg.get("master_audio") or "")
        audio_path = alt if alt.is_file() else None
    if audio_path is None or not audio_path.is_file():
        return {"success": True, "filename": "", "duration": float(pcfg.get("total_duration") or 0.0), "peaks": []}

    st = audio_path.stat()
    sig = (st.st_size, st.st_mtime_ns, int(max_bins))
    pdirs = resolve_project_dirs(proj_dir, config_data=cfg_data)
    work_audio = pdirs.get("audio_slices") or (proj_dir / "work" / "audio")
    cache_file = work_audio / ".waveform_peaks_v1.json"

    with _LOCK:
        mem = _WAVEFORM_MEM_CACHE.get(str(audio_path))
        if mem and mem[0] == sig:
            return mem[1]

    if cache_file.is_file():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            if (
                isinstance(cached, dict)
                and cached.get("filename") == audio_path.name
                and cached.get("size") == st.st_size
                and cached.get("mtime_ns") == st.st_mtime_ns
                and cached.get("max_bins") == int(max_bins)
                and isinstance(cached.get("peaks"), list)
            ):
                with _LOCK:
                    _WAVEFORM_MEM_CACHE[str(audio_path)] = (sig, cached)
                    _trim_dict(_WAVEFORM_MEM_CACHE, 24)
                return cached
        except Exception:
            pass

    sr = 400
    raw_pcm = b""
    dur = float(pcfg.get("total_duration") or 0.0)
    ffmpeg_bin = workspace_root / "tools" / "ffmpeg.exe"
    if not ffmpeg_bin.is_file():
        sys_ff = shutil.which("ffmpeg")
        ffmpeg_bin = Path(sys_ff) if sys_ff else ffmpeg_bin
    if ffmpeg_bin.is_file():
        try:
            proc = subprocess.run(
                [str(ffmpeg_bin), "-v", "error", "-i", str(audio_path), "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"],
                capture_output=True,
                timeout=30,
            )
            if proc.returncode == 0 and proc.stdout:
                raw_pcm = proc.stdout
                dur = round(len(raw_pcm) / float(2 * sr), 3)
        except Exception:
            raw_pcm = b""

    if not raw_pcm and audio_path.suffix.lower() == ".wav":
        try:
            with wave.open(str(audio_path), "rb") as wf:
                nch = wf.getnchannels()
                sw = wf.getsampwidth()
                fr = wf.getframerate()
                nf = wf.getnframes()
                if fr > 0:
                    dur = round(nf / float(fr), 3)
                if sw == 2 and nch >= 1 and nf > 0:
                    stride = max(1, (fr // sr) * nch)
                    raw = wf.readframes(nf)
                    arr = array.array("h")
                    arr.frombytes(raw[: len(raw) - (len(raw) % 2)])
                    sub = arr[::stride]
                    raw_pcm = sub.tobytes()
        except Exception:
            raw_pcm = b""

    if not raw_pcm:
        return {"success": False, "filename": audio_path.name, "duration": dur, "peaks": []}

    out = {
        "success": True,
        "filename": audio_path.name,
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "max_bins": int(max_bins),
        "duration": dur,
        "peaks": _bin_pcm_s16le(raw_pcm, max_bins),
    }
    try:
        work_audio.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(out, separators=(",", ":")), encoding="utf-8")
    except Exception:
        pass
    with _LOCK:
        _WAVEFORM_MEM_CACHE[str(audio_path)] = (sig, out)
        _trim_dict(_WAVEFORM_MEM_CACHE, 24)
    return out
