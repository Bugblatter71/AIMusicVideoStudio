"""Tier 0 automated render critique: CPU-only, pure-Python + ffmpeg metrics for rendered scene clips.

Detects (per scene, in a few seconds, zero model downloads):
- Timing: clip/chunk frame totals vs the global fps grid (cumulative chunk drift).
- Hard cuts / snaps: unplanned frame-difference spikes (e.g. `anchor_end` snapping, chunk seams).
- Motion health: background motion collapsing mid-clip (frozen steam/fog) and near-static clips.
- Lip-sync proxy: best grid-cell motion vs vocal envelope correlation, overall and per chunk (lag drift).
- Look discipline: colour leaking into monochrome scenes, luma flicker, grain energy in colour scenes.

Results are cached in `<project>/work/critique/<SID>.json` keyed by the active take, and a flag-only
contact sheet (`<SID>_flags.jpg`) is written only when issues are found.
"""

from __future__ import annotations

import array
import json
import math
import subprocess
import time
from pathlib import Path
from typing import Any

GW, GH = 96, 54          # motion analysis grid (pixels)
CX, CY = 8, 6            # motion cells (8 x 6 = 48 cells of 12 x 9 px)
WIN = 12                 # motion window length (frames, 0.5 s @ 24 fps)
CRITIQUE_VERSION = 1


def _run(cmd: list[str]) -> bytes:
    res = subprocess.run(cmd, capture_output=True)
    return res.stdout if res.returncode == 0 else b""


def _median(xs: list[float]) -> float:
    s = sorted(xs)
    if not s:
        return 0.0
    m = len(s) // 2
    return s[m] if len(s) % 2 else 0.5 * (s[m - 1] + s[m])


def _decode_gray(ffmpeg: Path, mp4: Path, w: int = GW, h: int = GH) -> list[bytes]:
    raw = _run([str(ffmpeg), "-v", "error", "-i", str(mp4), "-vf", f"scale={w}:{h}:flags=area,format=gray", "-f", "rawvideo", "-"])
    n = w * h
    return [raw[i:i + n] for i in range(0, len(raw) - n + 1, n)]


def _decode_chroma(ffmpeg: Path, mp4: Path, step: int = 6) -> list[float]:
    """Mean |U-128|+|V-128| per sampled frame (0 = perfect greyscale)."""
    w, h = 32, 18
    raw = _run([str(ffmpeg), "-v", "error", "-i", str(mp4), "-vf", f"select='not(mod(n\\,{step}))',scale={w}:{h},format=yuv444p",
                "-fps_mode", "passthrough", "-f", "rawvideo", "-"])
    n = w * h
    out: list[float] = []
    for i in range(0, len(raw) - 3 * n + 1, 3 * n):
        u, v = raw[i + n:i + 2 * n], raw[i + 2 * n:i + 3 * n]
        out.append(sum(abs(a - 128) + abs(b - 128) for a, b in zip(u, v)) / n)
    return out


def _grain_energy(ffmpeg: Path, mp4: Path, n_frames: int) -> float:
    """Median high-frequency residual (|Y - 4-neighbour mean|) over 3 frames at 320x180."""
    w, h = 320, 180
    picks = sorted({max(0, n_frames // 4), n_frames // 2, max(0, (3 * n_frames) // 4)})
    expr = "+".join(f"eq(n\\,{p})" for p in picks)
    raw = _run([str(ffmpeg), "-v", "error", "-i", str(mp4), "-vf", f"select='{expr}',scale={w}:{h},format=gray",
                "-fps_mode", "passthrough", "-f", "rawvideo", "-"])
    vals: list[float] = []
    n = w * h
    for off in range(0, len(raw) - n + 1, n):
        f = raw[off:off + n]
        acc, cnt = 0, 0
        for y in range(1, h - 1, 2):
            r = y * w
            for x in range(1, w - 1, 2):
                c = f[r + x]
                acc += abs(4 * c - f[r + x - 1] - f[r + x + 1] - f[r - w + x] - f[r + w + x])
                cnt += 1
        vals.append(acc / max(1, cnt) / 4.0)
    return round(_median(vals), 3)


def _audio_envelope(ffmpeg: Path, mp4: Path, fps: float, n_frames: int) -> list[float]:
    sr = 8000
    raw = _run([str(ffmpeg), "-v", "error", "-i", str(mp4), "-vn", "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"])
    if not raw:
        return []
    a = array.array("f")
    a.frombytes(raw[: len(raw) // 4 * 4])
    hop = sr / fps
    env: list[float] = []
    for i in range(n_frames):
        s, e = int(i * hop), int((i + 1) * hop)
        seg = a[s:e]
        env.append(math.sqrt(sum(x * x for x in seg) / len(seg)) if len(seg) else 0.0)
    return env


def _motion(frames: list[bytes]) -> tuple[list[float], list[list[float]], list[float]]:
    """Returns (global diff per frame, per-cell diff per frame, mean luma per frame)."""
    cell_of = [(y * CY // GH) * CX + (x * CX // GW) for y in range(GH) for x in range(GW)]
    cell_px = [0] * (CX * CY)
    for c in cell_of:
        cell_px[c] += 1
    g: list[float] = [0.0]
    cells: list[list[float]] = [[0.0] * (CX * CY)]
    luma: list[float] = [sum(frames[0]) / len(frames[0])] if frames else []
    for t in range(1, len(frames)):
        a, b = frames[t], frames[t - 1]
        acc = [0] * (CX * CY)
        for i, (p, q) in enumerate(zip(a, b)):
            d = p - q
            acc[cell_of[i]] += d if d >= 0 else -d
        cell_vals = [acc[c] / cell_px[c] for c in range(CX * CY)]
        cells.append(cell_vals)
        g.append(sum(acc) / len(a))
        luma.append(sum(a) / len(a))
    return g, cells, luma


def _corr(a: list[float], b: list[float]) -> float:
    n = min(len(a), len(b))
    if n < 8:
        return 0.0
    ma, mb = sum(a[:n]) / n, sum(b[:n]) / n
    sa = math.sqrt(sum((x - ma) ** 2 for x in a[:n]))
    sb = math.sqrt(sum((y - mb) ** 2 for y in b[:n]))
    if sa < 1e-9 or sb < 1e-9:
        return 0.0
    return sum((a[i] - ma) * (b[i] - mb) for i in range(n)) / (sa * sb)


def _lagged_corr(x: list[float], y: list[float], max_lag: int) -> tuple[int, float]:
    """Best (lag, r) where positive lag means `y` (video) lags behind `x` (audio)."""
    best = (0, -2.0)
    for lag in range(-max_lag, max_lag + 1):
        if lag >= 0:
            r = _corr(x[: len(x) - lag], y[lag:])
        else:
            r = _corr(x[-lag:], y[: len(y) + lag])
        if r > best[1]:
            best = (lag, r)
    return best


def _smooth(xs: list[float], k: int = 1) -> list[float]:
    return [sum(xs[max(0, i - k):i + k + 1]) / len(xs[max(0, i - k):i + k + 1]) for i in range(len(xs))]


def _issue(sev: str, code: str, msg: str, hint: str = "", t0: float | None = None, t1: float | None = None, chunk: str = "") -> dict:
    d = {"sev": sev, "code": code, "msg": msg}
    if hint:
        d["hint"] = hint
    if t0 is not None:
        d["t0"] = round(t0, 2)
    if t1 is not None:
        d["t1"] = round(t1, 2)
    if chunk:
        d["chunk"] = chunk
    return d


def analyze_clip(
    ffmpeg: Path, mp4: Path, *, fps: float = 24.0, expected_frames: int | None = None,
    chunk_frames: list[tuple[str, int]] | None = None, planned_cuts: set[int] | None = None,
    monochrome: bool = False, crt_selective: bool = False, color_world: bool = False,
    vocal: bool = False, vocal_chunks: set[str] | None = None, static_ok: set[str] | None = None,
    dynamic_chunks: set[str] | None = None,
) -> dict[str, Any]:
    """Runs all Tier 0 metrics on a clip and returns `{metrics, issues}`."""
    t_start = time.time()
    frames = _decode_gray(ffmpeg, mp4)
    n = len(frames)
    issues: list[dict] = []
    metrics: dict[str, Any] = {"frames": n, "duration": round(n / fps, 3)}
    if n < 4:
        return {"metrics": metrics, "issues": [_issue("high", "decode_failed", "Clip could not be decoded for analysis.")]}

    # --- Chunk boundaries & timing --------------------------------------------------------------
    bounds: list[tuple[str, int, int]] = []
    if chunk_frames:
        cur = 0
        for cid, nf in chunk_frames:
            bounds.append((cid, cur, cur + int(nf)))
            cur += int(nf)
        metrics["chunk_frames_total"] = cur
    if expected_frames:
        metrics["expected_frames"] = int(expected_frames)
        if chunk_frames and metrics["chunk_frames_total"] != expected_frames:
            drift = (metrics["chunk_frames_total"] - expected_frames) / fps * 1000.0
            issues.append(_issue("high" if abs(drift) >= 80 else "med", "chunk_drift",
                                 f"Chunks total {metrics['chunk_frames_total']}f vs timeline {expected_frames}f ({drift:+.0f} ms).",
                                 "Re-stitch chunks (fps-grid fix) or re-render the scene."))
        if n < expected_frames - 1:
            issues.append(_issue("med", "clip_short", f"Clip has {n}f but timeline needs {expected_frames}f; Stage 3 will hold the last frame.",
                                 "Re-render or extend the last chunk."))

    # --- Motion, cuts, seams, flicker -----------------------------------------------------------
    g, cells, luma = _motion(frames)
    med_g = _median(g[1:])
    metrics["motion_median"] = round(med_g, 2)
    planned = set(planned_cuts or set())
    cut_thr = max(6.0 * med_g, med_g + 18.0, 12.0)
    spikes = [t for t in range(1, n) if g[t] > cut_thr and t not in planned]
    # Isolated single-frame spikes are cuts/snaps; runs of consecutive spikes are rapid transforms (morph/scale jump)
    runs: list[list[int]] = []
    for t in spikes:
        if runs and t - runs[-1][-1] <= 2:
            runs[-1].append(t)
        else:
            runs.append([t])
    cuts = [r[0] for r in runs if len(r) <= 2]
    for r in runs:
        if len(r) >= 3:
            cid = next((b[0] for b in bounds if b[1] <= r[0] < b[2]), "")
            issues.append(_issue("med", "rapid_transform", f"Rapid whole-frame change {r[0] / fps:.2f}-{r[-1] / fps:.2f}s (morph, zoom or scale jump).",
                                 "If unintended, keep scale/proportions constant in the chunk prompt and check that start/end anchors share framing.",
                                 r[0] / fps, r[-1] / fps, chunk=cid))
    seam_frames = {b[1] for b in bounds[1:]}
    for t in cuts[:6]:
        cid = next((b[0] for b in bounds if b[1] <= t < b[2]), "")
        at_seam = any(abs(t - s) <= 1 for s in seam_frames)
        near_end = any(0 <= b[2] - t <= 8 for b in bounds) and not at_seam
        hint = ("Seam jump between chunks: keep both chunks in the same framing/setting or mark a deliberate cut with a chunk `anchor`."
                if at_seam else ("Snap near chunk end: the `anchor_end` image likely differs from where the motion was heading; loosen or remove `anchor_end`."
                                 if near_end else "Unplanned hard cut/jump inside the clip."))
        issues.append(_issue("high", "hard_cut", f"Sudden image jump at {t / fps:.2f}s (diff {g[t]:.0f} vs median {med_g:.1f}).", hint, t / fps, chunk=cid))
    for cid, s, _e in bounds[1:]:
        if s in planned or s >= n:
            continue
        local = [g[i] for i in range(max(1, s - 6), min(n, s + 7)) if i != s]
        ratio = g[s] / max(0.5, _median(local))
        if ratio > 3.0 and g[s] > 6.0 and not any(abs(s - t) <= 1 for t in cuts):
            issues.append(_issue("med", "seam_jump", f"Visible seam entering {cid} at {s / fps:.2f}s ({ratio:.1f}x local motion).",
                                 "Enable seam colour match / texture clamp, or align chunk prompts.", s / fps, chunk=cid))
    dl = [abs(luma[t] - luma[t - 1]) for t in range(1, n) if g[t] <= cut_thr]
    if dl:
        flick = _median(dl) + 0.5 * (sum(dl) / len(dl))
        metrics["luma_flicker"] = round(flick, 2)
        if flick > 3.0:
            issues.append(_issue("low", "luma_flicker", f"Brightness pumping/flicker (index {flick:.1f}).", "Lower colour-match decay or check exposure prompts."))

    # Background motion collapse (frozen steam/fog) & static clips
    wins: list[tuple[int, float, float]] = []
    for w0 in range(1, n - WIN + 1, WIN):
        avg = [sum(cells[t][c] for t in range(w0, w0 + WIN)) / WIN for c in range(CX * CY)]
        srt = sorted(avg)
        wins.append((w0, srt[len(srt) // 2], srt[-1]))
    if wins:
        bg_ref = _median([w[1] for w in wins[: max(2, len(wins) // 2)]])
        metrics["bg_motion_ref"] = round(bg_ref, 2)
        frozen: list[tuple[int, int]] = []
        for w0, bg, fg in wins:
            if bg_ref > 0.6 and bg < 0.3 * bg_ref:
                if frozen and frozen[-1][1] == w0:
                    frozen[-1] = (frozen[-1][0], w0 + WIN)
                else:
                    frozen.append((w0, w0 + WIN))
        for s, e in frozen:
            if e - s >= 2 * WIN:
                cid = next((b[0] for b in bounds if b[1] <= s < b[2]), "")
                intended = cid in (static_ok or set())
                expects_motion = dynamic_chunks is None or cid in dynamic_chunks
                sev = "high" if (expects_motion and not intended) else "low"
                why = " — prompt asks for a steady hold." if intended else ("" if expects_motion else " — no moving atmosphere requested, probably fine.")
                issues.append(_issue(sev, "motion_freeze",
                                     f"Background motion collapses {s / fps:.2f}-{e / fps:.2f}s (steam/fog/camera freeze){why or '.'}",
                                     "Chunk likely pinned to the same still at both ends: remove its `anchor_end` and prompt continuous background motion.",
                                     s / fps, e / fps, chunk=cid))
        if med_g < 0.5:
            issues.append(_issue("med", "near_static", f"Clip is nearly static (median motion {med_g:.2f}).", "Add explicit camera/subject motion to the prompt."))

    # --- Lip-sync proxy -------------------------------------------------------------------------
    if vocal:
        env = _audio_envelope(ffmpeg, mp4, fps, n)
        if env and max(env) > 1e-4:
            peak = max(env)
            active = [e > 0.08 * peak for e in env]
            metrics["vocal_active_frac"] = round(sum(active) / n, 2)
            denv = _smooth([0.0] + [abs(env[i] - env[i - 1]) for i in range(1, n)])
            rows_ok = [c for c in range(CX * CY) if c // CX < CY - 1]
            cands = []
            for c in rows_ok:
                series = _smooth([cells[t][c] for t in range(n)])
                cands.append((_corr(denv, series), c))
            cands.sort(reverse=True)
            best_c = cands[0][1]
            mouth = _smooth([cells[t][best_c] for t in range(n)])
            lag, r = _lagged_corr(denv, mouth, 8)
            metrics["lipsync_r"] = round(r, 3)
            metrics["lipsync_lag_ms"] = round(lag / fps * 1000.0)
            metrics["lipsync_cell"] = best_c
            if metrics["vocal_active_frac"] > 0.25 and r < 0.12:
                issues.append(_issue("med", "lipsync_weak", f"Mouth motion barely follows the vocal (r={r:.2f}, proxy).",
                                     "Ask for clearly visible lip movements synchronized with the vocal; avoid gestures competing with the mouth."))
            elif r >= 0.25 and (lag >= 3 or lag <= -4):
                # Video slightly leading audio is natural (anticipatory articulation); video lagging audio is far more noticeable
                issues.append(_issue("high" if lag >= 3 else "med", "lipsync_offset", f"Mouth motion offset ~{lag / fps * 1000:+.0f} ms vs vocal (proxy, r={r:.2f}).",
                                     "Check audio slice start vs fps grid / chunk boundaries."))
            per_chunk = []
            for cid, s, e in bounds:
                if vocal_chunks is not None and cid not in vocal_chunks:
                    continue
                if e - s >= 48:
                    lg, rr = _lagged_corr(denv[s:e], mouth[s:e], 8)
                    per_chunk.append({"chunk": cid, "lag_ms": round(lg / fps * 1000.0), "r": round(rr, 2)})
            if per_chunk:
                metrics["lipsync_chunks"] = per_chunk
                good = [p for p in per_chunk if p["r"] >= 0.25]
                if len(good) >= 3:
                    lags = [p["lag_ms"] for p in good]
                    if lags[-1] - lags[0] >= 120 and lags == sorted(lags):
                        issues.append(_issue("high", "lipsync_drift", f"Lip-sync lag grows across chunks ({lags[0]} -> {lags[-1]} ms).",
                                             "Cumulative chunk drift: re-stitch chunks on the fps grid."))

    # --- Look discipline ------------------------------------------------------------------------
    chroma = _decode_chroma(ffmpeg, mp4)
    if chroma:
        metrics["chroma_mean"] = round(sum(chroma) / len(chroma), 2)
        metrics["chroma_max"] = round(max(chroma), 2)
        if monochrome and not crt_selective and metrics["chroma_max"] > 4.0:
            worst = chroma.index(max(chroma)) * 6
            issues.append(_issue("high", "color_leak", f"Colour leaks into a monochrome scene (chroma {metrics['chroma_max']:.1f}).",
                                 "Keep `filters.monochrome` on and add colour negatives; Stage 2 discipline filter should neutralise it.", worst / fps))
    if color_world:
        ge = _grain_energy(ffmpeg, mp4, n)
        metrics["grain"] = ge
        if ge > 6.0:
            issues.append(_issue("low", "grain", f"High grain/noise energy in a colour-world scene ({ge:.1f}).",
                                 "Remove film-grain wording from the anchor/scene prompt and add grain negatives."))

    metrics["analysis_s"] = round(time.time() - t_start, 1)
    order = {"high": 0, "med": 1, "low": 2}
    issues.sort(key=lambda d: (order.get(d["sev"], 3), d.get("t0", 0.0)))
    return {"metrics": metrics, "issues": issues}


def make_flag_sheet(ffmpeg: Path, mp4: Path, issues: list[dict], out_jpg: Path, fps: float = 24.0, max_tiles: int = 6) -> Path | None:
    """Writes one small chronological contact sheet with only the flagged moments."""
    ts = sorted({round(float(i.get("t0", 0.0)) * fps) for i in issues if i.get("t0") is not None})[:max_tiles]
    if not ts:
        return None
    expr = "+".join(f"eq(n\\,{max(0, f)})" for f in ts)
    out_jpg.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run([str(ffmpeg), "-y", "-v", "error", "-i", str(mp4), "-vf",
                          f"select='{expr}',scale=320:-2,tile={len(ts)}x1", "-frames:v", "1", "-q:v", "4", str(out_jpg)],
                         capture_output=True)
    return out_jpg if res.returncode == 0 and out_jpg.is_file() else None


# ----------------------------------------------------------------------------------------------
# Project-level helpers (ProjectContext-aware)
# ----------------------------------------------------------------------------------------------

def critique_dir(ctx: Any) -> Path:
    d = Path(ctx.project_dir) / "work" / "critique"
    d.mkdir(parents=True, exist_ok=True)
    return d


def anchor_id_from_cfg(acfg: dict | str | None) -> str:
    """Extracts canonical anchor ID (e.g. 'A09', 'A14b') from an anchor dict or filename/string."""
    if isinstance(acfg, dict):
        if acfg.get("id"):
            return str(acfg["id"])
        raw = str(acfg.get("output_filename") or acfg.get("filename") or "")
    else:
        raw = str(acfg or "")
    if not raw:
        return ""
    try:
        from .prompts import extract_anchor_id
        aid = extract_anchor_id(raw)
        if aid:
            return aid
    except Exception:
        pass
    return Path(raw).stem


def resolve_anchor_file(ctx: Any, aid: str, a_cfg: dict | None = None) -> Path | None:
    """Finds an anchor image on disk cleanly without mutating project config."""
    adir = Path(getattr(ctx, "anchors_dir", None) or (Path(ctx.project_dir) / "work" / "anchors"))
    for cand in ((a_cfg or {}).get("filename"), (a_cfg or {}).get("output_filename"), f"{aid}.jpg", f"{aid}.png"):
        if cand:
            p = Path(str(cand))
            if not p.is_absolute():
                p = adir / (p.name if p.suffix else f"{p.name}.jpg")
            if p.is_file():
                return p
    if adir.is_dir() and aid:
        hits = sorted(adir.glob(f"{aid}_*.*")) + sorted(adir.glob(f"{aid}.*"))
        return next((h for h in hits if h.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp")), None)
    return None


def _probe_dims(ffmpeg: Path, media: Path) -> tuple[int, int]:
    ffprobe = ffmpeg.with_name("ffprobe.exe" if ffmpeg.name.endswith(".exe") else "ffprobe")
    if ffprobe.is_file():
        out = _run([str(ffprobe), "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", str(media)])
        parts = out.decode("utf-8", errors="ignore").strip().split("x")
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            return int(parts[0]), int(parts[1])
    return 0, 0


def _luma_mean(ffmpeg: Path, img: Path) -> float:
    frames = _decode_gray(ffmpeg, img, w=32, h=18)
    if not frames:
        return -1.0
    return round(sum(frames[0]) / max(1, len(frames[0])), 1)


def load_scene_critique(ctx: Any, sid: str) -> dict | None:
    p = critique_dir(ctx) / f"{sid}.json"
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def save_scene_critique(ctx: Any, sid: str, data: dict) -> None:
    p = critique_dir(ctx) / f"{sid}.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    tmp.replace(p)


def resolve_scene_clip(ctx: Any, sc: dict, take_id: str | None = None) -> tuple[Path | None, str, str]:
    """Returns (target clip path, take key, canonical out_name), targeting explicit `take_id` when given."""
    from .critique_takes import resolve_target_take_clip
    clip, key, out_name, _ = resolve_target_take_clip(ctx, sc, take_id=take_id)
    return clip, key, out_name


def same_take_key(a: str | None, b: str | None) -> bool:
    """True when two take keys represent the same clip (tolerating mtime shifts on immutable vaulted takes and file adoption)."""
    sa, sb = str(a or ""), str(b or "")
    if not sa or not sb:
        return False
    if sa == sb:
        return True
    pa, pb = sa.split(":", 2), sb.split(":", 2)
    if len(pa) >= 2 and len(pb) >= 2:
        if (pa[0] == "file" or pb[0] == "file") and sa.split(":", 1)[1] == sb.split(":", 1)[1]:
            return True
        if pa[0] != "file" and pa[0] == pb[0] and (pa[1] == pb[1] or pa[1] == "0" or pb[1] == "0"):
            return True
    return False


def _scene_chunk_info(ctx: Any, sc: dict, out_name: str) -> tuple[list[tuple[str, int]] | None, set[int], set[str]]:
    chunks = [c for c in (sc.get("chunks") or []) if isinstance(c, dict)]
    if not chunks:
        return None, set(), set()
    cstate_p = Path(ctx.renders_dir) / "chunks" / sc["id"] / "chunk_state.json"
    try:
        cst = json.loads(cstate_p.read_text(encoding="utf-8")).get("chunks") or {}
    except Exception:
        cst = {}
    frames: list[tuple[str, int]] = []
    planned: set[int] = set()
    vocal_chunks: set[str] = set()
    cur = 0
    for i, c in enumerate(chunks, 1):
        cid = str(c.get("id") or f"c{i:02d}")
        nf = int((cst.get(cid) or {}).get("frames") or 0)
        if nf <= 0:
            return None, set(), set()
        if i > 1 and str(c.get("anchor") or "").strip():
            planned.add(cur)
        if str(c.get("stem") or sc.get("stem") or "").lower() not in ("silent", "none", ""):
            vocal_chunks.add(cid)
        frames.append((cid, nf))
        cur += nf
    return frames, planned, vocal_chunks


def critique_scene(ctx: Any, sid: str, force: bool = False, sheet: bool = True, take_id: str | None = None, dense_strip: bool = False) -> dict:
    """Runs (or returns cached) Tier 0 critique for a target `take_id` (or active take) and persists per-take state."""
    from .critique_takes import (
        get_take_entry, load_scene_chunk_bounds_sec, make_dense_review_strip,
        merge_scene_critique_doc, resolve_target_take_clip, review_strip_path, take_id_from_key,
    )

    sc = next((s for s in ctx.scenes if str(s.get("id") or "").upper() == str(sid).upper()), None)
    if sc is None:
        return {"scene_id": sid, "error": "scene not found"}
    clip, key, out_name, tk_meta = resolve_target_take_clip(ctx, sc, take_id=take_id)
    if clip is None:
        return {"scene_id": sc["id"], "error": "no rendered clip"}
    _, active_key, _, _ = resolve_target_take_clip(ctx, sc, take_id=None)
    eff_tid = str(take_id or (tk_meta or {}).get("take_id") or take_id_from_key(key) or "").strip()

    prev = load_scene_critique(ctx, sc["id"]) or {}
    cached = get_take_entry(prev, eff_tid or None, same_key_fn=same_take_key) if eff_tid else prev
    if not force and isinstance(cached, dict) and same_take_key(cached.get("take_key"), key) and cached.get("tier0"):
        return cached
    fps = float(getattr(ctx, "fps", 24) or 24)
    h_pad, t_pad = ctx.get_scene_render_padding(sc) if hasattr(ctx, "get_scene_render_padding") else (0.0, 0.0)
    exp_f = int(round((float(sc["end"]) + t_pad) * fps)) - int(round(max(0.0, float(sc["start"]) - h_pad) * fps))
    chunk_frames, planned, vocal_chunks = _scene_chunk_info(ctx, sc, out_name)
    filters = sc.get("filters") if isinstance(sc.get("filters"), dict) else {}
    mono = bool(filters.get("monochrome") or filters.get("greyscale"))
    mode = str(sc.get("mode") or "solo").lower()
    vocal = mode not in ("silent", "silent_locked", "ambient") and str(sc.get("stem") or "").lower() not in ("silent", "none")
    text = str(sc.get("prompt") or "").lower()
    color_world = (not mono) and "black-and-white" not in text and "monochrome" not in text
    import re as _re
    hold_re = _re.compile(r"\b(steady|motionless|dormant|still|stop\w*|slows?|pauses?|come[s]? (gently )?to rest|holding completely)\b")
    static_ok = {str(c.get("id") or f"c{i:02d}") for i, c in enumerate(sc.get("chunks") or [], 1)
                 if isinstance(c, dict) and hold_re.search(str(c.get("prompt") or "").lower())}
    if not sc.get("chunks") and hold_re.search(text):
        static_ok.add("")
    dyn_re = _re.compile(r"\b(steam|fog|smoke|mist|cloud|clouds|rain|swirl\w*|billow\w*|drift\w*|spin\w*|lightning|sparks?|waves?|rings?|flames?|crowd)\b")
    dynamic_chunks = {str(c.get("id") or f"c{i:02d}") for i, c in enumerate(sc.get("chunks") or [], 1)
                      if isinstance(c, dict) and dyn_re.search(str(c.get("prompt") or text).lower())}
    if not sc.get("chunks") and dyn_re.search(text):
        dynamic_chunks.add("")
    t0 = analyze_clip(
        ctx.ffmpeg, clip, fps=fps, expected_frames=exp_f, chunk_frames=chunk_frames, planned_cuts=planned,
        monochrome=mono, crt_selective=bool(filters.get("selective_color_crt")), color_world=color_world,
        vocal=vocal, vocal_chunks=vocal_chunks if chunk_frames else None, static_ok=static_ok, dynamic_chunks=dynamic_chunks,
    )
    sheet_rel = ""
    if sheet and t0["issues"]:
        sp = make_flag_sheet(ctx.ffmpeg, clip, t0["issues"], critique_dir(ctx) / f"{sc['id']}_flags.jpg", fps=fps)
        sheet_rel = sp.name if sp else ""
    if dense_strip:
        dur_s = float((t0.get("metrics") or {}).get("duration") or max(0.5, float(sc.get("end", 0)) - float(sc.get("start", 0)) or 3.0))
        a_s = resolve_anchor_file(ctx, anchor_id_from_cfg(sc.get("anchor_id") or sc.get("anchor"))) if (sc.get("anchor_id") or sc.get("anchor")) else None
        a_e = resolve_anchor_file(ctx, anchor_id_from_cfg(sc.get("anchor_end"))) if sc.get("anchor_end") else None
        c_bounds = load_scene_chunk_bounds_sec(ctx, sc, fps=fps)
        make_dense_review_strip(
            ctx.ffmpeg, clip, dur_s, review_strip_path(ctx, sc["id"], key, eff_tid),
            chunk_bounds=c_bounds, issues=t0["issues"], anchor_start=a_s, anchor_end=a_e,
        )
    prev_t1 = cached.get("tier1") if (isinstance(cached, dict) and same_take_key(cached.get("take_key"), key)) else None
    merged = merge_scene_critique_doc(
        prev,
        sid=sc["id"],
        take_key=key,
        active_key=active_key,
        clip_name=clip.name,
        created_at=round(time.time(), 3),
        tier0=t0,
        sheet=sheet_rel,
        tier1=prev_t1,
        tier1_pending=(prev_t1 is None),
        take_id=eff_tid or None,
        take_number=(tk_meta or {}).get("take_number"),
        version=CRITIQUE_VERSION,
        same_key_fn=same_take_key,
    )
    save_scene_critique(ctx, sc["id"], merged)
    return get_take_entry(merged, eff_tid or None, same_key_fn=same_take_key) or merged


def summarize(data: dict | None, active_key: str | None = None) -> dict:
    """Compact badge-style summary for UI/queue rows."""
    if not data or data.get("error"):
        return {"state": "none"}
    issues = ((data.get("tier0") or {}).get("issues")) or []
    t1 = data.get("tier1") or {}
    failed = [c for c in (t1.get("checks") or []) if not c.get("passed", True)]

    def _conf(c: dict) -> float:
        if c.get("confidence") is not None:
            return float(c["confidence"])
        if c.get("p_yes") is not None:
            p = float(c["p_yes"])
            return max(p, 1.0 - p)
        return 1.0

    hi = sum(1 for i in issues if i["sev"] == "high") + sum(1 for c in failed if _conf(c) >= 0.75)
    med = sum(1 for i in issues if i["sev"] == "med") + sum(1 for c in failed if 0.60 <= _conf(c) < 0.75)
    low = sum(1 for i in issues if i["sev"] == "low") + sum(1 for c in failed if _conf(c) < 0.60)
    state = "bad" if hi else ("warn" if med else "ok")
    tk = str(data.get("take_key") or "")
    stale = bool(active_key and not same_take_key(tk, active_key))
    vlm_ok = bool(t1) and (not t1.get("take_key") or same_take_key(t1.get("take_key"), tk))
    return {
        "state": state, "high": hi, "med": med, "low": low,
        "vlm": vlm_ok, "vlm_pending": bool(data.get("tier1_pending")) and not vlm_ok,
        "vlm_model": t1.get("model") if vlm_ok else None,
        "clip": data.get("clip") or "", "take_key": tk, "checked_at": data.get("created_at"), "stale": stale,
    }


def summarize_all_scenes(ctx_or_dir: Any) -> dict[str, dict]:
    """Reads cached critique JSON badges across a project without invoking ffmpeg."""
    pdir = Path(getattr(ctx_or_dir, "project_dir", ctx_or_dir))
    cdir = pdir / "work" / "critique"
    out: dict[str, dict] = {}
    if not cdir.is_dir():
        return out
    for p in sorted(cdir.glob("*.json")):
        if p.name in ("anchors.json", "review_state.json"):
            continue
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        sid = str(d.get("scene_id") or p.stem).upper()
        out[sid] = summarize(d)
    return out


def format_report(data: dict) -> str:
    """Token-lean text report (one header line + one line per issue/failed check)."""
    if data.get("error"):
        return f"{data.get('scene_id')}: {data['error']}"
    m = (data.get("tier0") or {}).get("metrics") or {}
    s = summarize(data)
    ts_str = time.strftime("%H:%M", time.localtime(float(data["created_at"]))) if data.get("created_at") else ""
    vlm_tag = f" vlm={s['vlm_model']}" if s.get("vlm_model") else (" vlm=pending" if s.get("vlm_pending") else "")
    head = (f"{data['scene_id']} [{s['state'].upper()}] {m.get('frames')}f"
            + (f" exp={m['expected_frames']}" if "expected_frames" in m else "")
            + (f" lip r={m['lipsync_r']} lag={m['lipsync_lag_ms']}ms" if "lipsync_r" in m else "")
            + (f" chroma={m.get('chroma_max')}" if "chroma_max" in m else "")
            + (f" grain={m['grain']}" if "grain" in m else "")
            + (f" clip={data['clip']}" if data.get("clip") else "")
            + (f" @{ts_str}" if ts_str else "")
            + vlm_tag
            + (f" sheet={data['sheet']}" if data.get("sheet") else ""))
    lines = [head]
    for i in (data.get("tier0") or {}).get("issues") or []:
        tt = f" @{i['t0']:.2f}s" if "t0" in i else ""
        lines.append(f"  - {i['sev']}:{i['code']}{tt}{' ' + i['chunk'] if i.get('chunk') else ''}: {i['msg']}" + (f" -> {i['hint']}" if i.get("hint") else ""))
    for c in ((data.get("tier1") or {}).get("checks") or []):
        if not c.get("passed", True):
            lines.append(f"  - vlm:FAIL '{c['q']}' expected {c['expect']} got {c['answer']} (p_yes={c.get('p_yes')})")
    return "\n".join(lines)



def load_anchors_critique(ctx: Any) -> dict:
    p = critique_dir(ctx) / "anchors.json"
    if p.is_file():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"version": CRITIQUE_VERSION, "anchors": {}, "pairs": {}}


def save_anchors_critique(ctx: Any, doc: dict) -> None:
    p = critique_dir(ctx) / "anchors.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    tmp.replace(p)


def critique_anchors(ctx: Any, anchor_ids: list[str] | None = None, force: bool = False) -> dict:
    """Runs Tier 0 CPU pre-flight checks across Stage 1 anchor images and caches anchors.json."""
    cfg = getattr(ctx, "raw", None) or getattr(ctx, "cfg", None) or {}
    doc = load_anchors_critique(ctx)
    anchors_src = getattr(ctx, "anchors", None) if getattr(ctx, "anchors", None) is not None else cfg.get("anchors")
    scenes_src = getattr(ctx, "scenes", None) if getattr(ctx, "scenes", None) is not None else cfg.get("scenes")
    anchors_cfg = [a for a in (anchors_src or []) if isinstance(a, dict) and anchor_id_from_cfg(a)]
    wanted = {str(x).upper() for x in anchor_ids} if anchor_ids else None
    mono_used = {aid for s in (scenes_src or []) if isinstance(s, dict) and (s.get("filters") or {}).get("monochrome") and not (s.get("filters") or {}).get("selective_color_crt")
                 for aid in (anchor_id_from_cfg(s.get("anchor_id") or s.get("anchor")), anchor_id_from_cfg(s.get("anchor_end"))) if aid}
    sel_used = {aid for s in (scenes_src or []) if isinstance(s, dict) and (s.get("filters") or {}).get("selective_color_crt")
                for aid in (anchor_id_from_cfg(s.get("anchor_id") or s.get("anchor")), anchor_id_from_cfg(s.get("anchor_end"))) if aid}
    color_hints = ("full-color", "full color", "full-colour", "vivid", "golden", "sapphire", "emerald")
    sel_hints = ("selective", "copper", "amber", "orange", "full-color", "full color", "crt")
    out_anchors: dict[str, dict] = dict(doc.get("anchors") or {})

    for acfg in anchors_cfg:
        aid = anchor_id_from_cfg(acfg)
        if wanted and aid.upper() not in wanted:
            continue
        prev = out_anchors.get(aid) or {}
        img = resolve_anchor_file(ctx, aid, acfg)
        if img is None:
            out_anchors[aid] = {"id": aid, "status": "missing", "issues": [_issue("high", "missing_anchor", f"Anchor image {aid} missing on disk.", "Generate Stage 1 anchor first.")]}
            continue
        st = img.stat()
        key = f"{img.name}:{st.st_size}:{int(st.st_mtime)}"
        if not force and prev.get("take_key") == key and prev.get("version") == CRITIQUE_VERSION and "tier0" in prev:
            continue
        w, h = _probe_dims(ctx.ffmpeg, img)
        chroma = _decode_chroma(ctx.ffmpeg, img, step=1)
        cmax = round(chroma[0], 2) if chroma else 0.0
        lmean = _luma_mean(ctx.ffmpeg, img)
        txt = (str(acfg.get("prompt") or "") + " " + img.name).lower()
        is_sel = aid in sel_used or any(sh in txt for sh in sel_hints)
        mono = (not is_sel) and (aid in mono_used or ("monochrome" in txt) or ("greyscale" in txt) or ("black-and-white" in txt))
        color_world = (not mono) and any(hc in txt for hc in color_hints)
        metrics: dict[str, Any] = {"file": img.name, "chroma_max": cmax}
        if w and h:
            metrics["width"], metrics["height"] = w, h
        if lmean >= 0:
            metrics["luma_mean"] = lmean
        if color_world:
            metrics["grain"] = _grain_energy(ctx.ffmpeg, img, 1)
        issues: list[dict] = []
        if w and h and min(w, h) < 512:
            issues.append(_issue("med", "low_res", f"Anchor resolution {w}x{h} is below 512px.", "Regenerate at studio anchor resolution."))
        if 0 <= lmean < 8.0 or lmean > 247.0:
            issues.append(_issue("high", "bad_exposure", f"Anchor exposure extreme (luma mean {lmean}).", "Check Stage 1 prompt / negative prompt and regenerate."))
        if mono and cmax > 8.0:
            issues.append(_issue("high", "color_leak", f"Colour leaks into monochrome anchor (chroma {cmax:.1f}).", "Add black-and-white / greyscale constraints and colour negatives."))
        elif mono and cmax > 4.5:
            issues.append(_issue("low", "warm_tint", f"Mild warm/cool tint in monochrome anchor (chroma {cmax:.1f}).", "Stage 2 monochrome filter will strip it; regenerate if keeping pure greyscale."))
        if color_world and metrics.get("grain", 0.0) > 6.5:
            issues.append(_issue("low", "grain", f"High grain energy in colour-world anchor ({metrics['grain']:.1f}).", "Remove grain words from anchor prompt."))
        out_anchors[aid] = {
            "version": CRITIQUE_VERSION, "id": aid, "take_key": key, "status": "ok" if not issues else "flagged",
            "tier0": {"metrics": metrics, "issues": issues},
            "tier1": prev.get("tier1") if prev.get("take_key") == key else None,
        }

    doc["version"] = CRITIQUE_VERSION
    doc["updated_at"] = round(time.time(), 3)
    doc["anchors"] = out_anchors
    save_anchors_critique(ctx, doc)
    return doc


def format_anchors_report(doc: dict, only_issues: bool = False) -> str:
    """Compact text report for anchors + start/anchor_end pair checks."""
    lines: list[str] = []
    for aid in sorted((doc.get("anchors") or {}).keys()):
        a = doc["anchors"][aid]
        issues = list(((a.get("tier0") or {}).get("issues")) or a.get("issues") or [])
        t1_fail = [c for c in ((a.get("tier1") or {}).get("checks") or []) if not c.get("passed", True)]
        if only_issues and not issues and not t1_fail:
            continue
        state = "MISSING" if a.get("status") == "missing" else ("BAD" if (any(i["sev"] == "high" for i in issues) or t1_fail) else ("WARN" if issues else "OK"))
        m = (a.get("tier0") or {}).get("metrics") or {}
        dim = f" {m['width']}x{m['height']}" if m.get("width") else ""
        chr_s = f" chroma={m['chroma_max']}" if "chroma_max" in m else ""
        lines.append(f"ANCHOR {aid} [{state}]{dim}{chr_s}")
        for i in issues:
            lines.append(f"  - {i['sev']}:{i['code']}: {i['msg']} -> {i['hint']}")
        for c in t1_fail:
            lines.append(f"  - vlm:FAIL '{c['q']}' expected {c['expect']} got {c['answer']} (p_yes={c.get('p_yes')})")
    for pkey, p in sorted((doc.get("pairs") or {}).items()):
        t1_fail = [c for c in (p.get("checks") or []) if not c.get("passed", True)]
        if only_issues and not t1_fail:
            continue
        lines.append(f"PAIR {p.get('a1')}->{p.get('a2')} ({p.get('scene_id', '')}) [{'FAIL' if t1_fail else 'OK'}]")
        for c in t1_fail:
            lines.append(f"  - vlm:FAIL '{c['q']}' expected {c['expect']} got {c['answer']} (p_yes={c.get('p_yes')})")
    return "\n".join(lines) if lines else "No anchors checked."
