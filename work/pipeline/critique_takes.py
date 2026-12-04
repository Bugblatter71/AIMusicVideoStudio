"""Per-take critique resolution, storage merging, scaled sampling, and dense review strips."""

from __future__ import annotations

import copy
import json
import math
import subprocess
import time
from pathlib import Path
from typing import Any

from .project_paths import resolve_manifest_active_take_clip, resolve_project_dirs, resolve_vault_media_path
from .upscale import resolve_scene_canonical_stem


def _load_takes_manifest(proj_dir: Path) -> dict:
    p = Path(proj_dir) / "work" / "takes_manifest.json"
    if not p.is_file():
        return {}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def take_id_from_key(take_key: str | None) -> str:
    tk = str(take_key or "").strip()
    if ":" in tk:
        head = tk.split(":", 1)[0].strip()
        if head and head != "file":
            return head
    return ""


def _resolve_take_mp4(proj_dir: Path, renders_dir: Path, t_obj: dict) -> Path | None:
    vpath = resolve_vault_media_path(proj_dir, renders_dir, t_obj)
    if vpath and vpath.is_file():
        return vpath
    out_n = str(t_obj.get("out_name") or "").strip()
    if out_n and (renders_dir / f"{out_n}.mp4").is_file():
        return renders_dir / f"{out_n}.mp4"
    return None


def resolve_target_take_clip(
    ctx: Any, sc: dict, take_id: str | None = None
) -> tuple[Path | None, str, str, dict[str, Any] | None]:
    """Resolves `(clip_path, take_key, out_name, take_dict)` for a specific vaulted take_id or the active take."""
    _, vrspec = ctx.resolve_video_renderer(sc)
    res_str = ctx.resolve_scene_resolution(sc, vrspec)
    out_name, _, _ = resolve_scene_canonical_stem(sc, ctx.renders_dir, res_str)
    pdir = Path(ctx.project_dir)
    rdir = Path(ctx.renders_dir)
    sid = str(sc.get("id") or "").strip()

    req_tid = str(take_id or "").strip()
    if req_tid:
        mf = _load_takes_manifest(pdir)
        scenes = mf.get("scenes") if isinstance(mf, dict) else None
        sd = next((v for k, v in (scenes or {}).items() if str(k).upper() == sid.upper()), None) if isinstance(scenes, dict) else None
        takes = (sd.get("takes") or []) if isinstance(sd, dict) else []
        t_obj = next((t for t in takes if isinstance(t, dict) and str(t.get("take_id") or "") == req_tid), None)
        if t_obj is not None:
            clip = _resolve_take_mp4(pdir, rdir, t_obj)
            if clip is not None and clip.is_file():
                st = clip.stat()
                return clip, f"{req_tid}:{st.st_size}:{int(st.st_mtime)}", out_name, t_obj

    clip, tk = resolve_manifest_active_take_clip(pdir, sid, rdir)
    if clip is None or not clip.is_file():
        cand = rdir / f"{out_name}.mp4"
        clip = cand if cand.is_file() else None
    if clip is None and rdir.is_dir():
        hits = [
            p for p in rdir.glob(f"{sid}_*.mp4")
            if "_Pass1_Left" not in p.name and "placeholder" not in p.name.lower() and not p.name.endswith(".tmp.mp4")
        ]
        if hits:
            clip = max(hits, key=lambda p: ("pass2_final" in p.name.lower(), p.stat().st_mtime))
    if clip is None:
        return None, "", out_name, tk
    st = clip.stat()
    key = f"{(tk or {}).get('take_id') or 'file'}:{st.st_size}:{int(st.st_mtime)}"
    return clip, key, out_name, tk


def get_take_entry(doc: dict | None, take_id: str | None = None, same_key_fn=None) -> dict | None:
    """Returns per-take critique dict when `take_id` is stored in `by_take`, or top-level doc."""
    if not isinstance(doc, dict):
        return None
    req_tid = str(take_id or "").strip()
    by_take = doc.get("by_take") if isinstance(doc.get("by_take"), dict) else {}
    if req_tid:
        if req_tid in by_take and isinstance(by_take[req_tid], dict):
            return by_take[req_tid]
        doc_tid = take_id_from_key(doc.get("take_key"))
        if doc_tid == req_tid or (same_key_fn and same_key_fn(doc.get("take_key"), f"{req_tid}:0:0")):
            return doc
        return None
    return doc


def merge_scene_critique_doc(
    prev_doc: dict | None,
    *,
    sid: str,
    take_key: str,
    active_key: str,
    clip_name: str,
    created_at: float,
    tier0: dict,
    sheet: str,
    tier1: dict | None = None,
    tier1_pending: bool = True,
    take_id: str | None = None,
    take_number: int | None = None,
    version: int = 1,
    same_key_fn=None,
) -> dict:
    """Merges a take's critique into per-scene storage while preserving `active_key` badges on top-level fields."""
    prev = copy.deepcopy(prev_doc) if isinstance(prev_doc, dict) else {}
    by_take = dict(prev.get("by_take") or {}) if isinstance(prev.get("by_take"), dict) else {}

    eff_tid = str(take_id or take_id_from_key(take_key) or "").strip()
    if prev.get("take_key") and prev.get("tier0"):
        prev_tid = take_id_from_key(prev.get("take_key"))
        if prev_tid and prev_tid not in by_take:
            by_take[prev_tid] = {
                "scene_id": sid, "take_id": prev_tid, "take_key": prev.get("take_key"),
                "clip": prev.get("clip", ""), "created_at": prev.get("created_at"),
                "tier0": prev.get("tier0"), "sheet": prev.get("sheet", ""),
                "tier1": prev.get("tier1"), "tier1_pending": bool(prev.get("tier1_pending")),
            }

    take_rec: dict[str, Any] = {
        "scene_id": sid,
        "take_id": eff_tid,
        "take_key": take_key,
        "clip": clip_name,
        "created_at": created_at,
        "tier0": tier0,
        "sheet": sheet,
        "tier1": tier1,
        "tier1_pending": tier1_pending,
    }
    if take_number is not None:
        take_rec["take_number"] = take_number
    if eff_tid:
        by_take[eff_tid] = take_rec

    def _matches(a: str | None, b: str | None) -> bool:
        return bool(same_key_fn(a, b)) if same_key_fn else bool(a and b and a == b)

    is_active_target = (not active_key) or _matches(take_key, active_key)
    prev_matches_active = bool(active_key and prev.get("tier0") and _matches(prev.get("take_key"), active_key))

    if is_active_target or not prev_matches_active:
        top = dict(take_rec)
    else:
        top = {k: v for k, v in prev.items() if k != "by_take"}

    top["version"] = version
    top["scene_id"] = sid
    if eff_tid:
        top["latest_take_id"] = eff_tid
    top["latest_take_key"] = take_key
    top["by_take"] = by_take
    return top


def apply_tier1_to_doc(
    doc: dict | None,
    *,
    sid: str,
    target_take_id: str | None,
    target_take_key: str,
    tier1_payload: dict,
    same_key_fn=None,
) -> dict:
    """Applies Tier 1 VLM results to the targeted vaulted take record (and top-level if it matches)."""
    out = copy.deepcopy(doc) if isinstance(doc, dict) else {"version": 1, "scene_id": sid}
    by_take = dict(out.get("by_take") or {}) if isinstance(out.get("by_take"), dict) else {}
    eff_tid = str(target_take_id or take_id_from_key(target_take_key) or "").strip()

    def _matches(a: str | None, b: str | None) -> bool:
        return bool(same_key_fn(a, b)) if same_key_fn else bool(a and b and a == b)

    if eff_tid and eff_tid in by_take and isinstance(by_take[eff_tid], dict):
        rec = dict(by_take[eff_tid])
        rec["tier1"] = tier1_payload
        rec["tier1_pending"] = False
        by_take[eff_tid] = rec
    elif eff_tid:
        by_take[eff_tid] = {
            "scene_id": sid, "take_id": eff_tid, "take_key": target_take_key,
            "tier1": tier1_payload, "tier1_pending": False,
        }

    top_tk = out.get("take_key") or ""
    if (not top_tk) or (not eff_tid) or _matches(top_tk, target_take_key) or take_id_from_key(top_tk) == eff_tid:
        out["tier1"] = tier1_payload
        out["tier1_pending"] = False
    out["by_take"] = by_take
    return out


def load_scene_chunk_bounds_sec(ctx: Any, sc: dict, fps: float = 24.0) -> list[tuple[str, float, float]]:
    """Returns `[(chunk_id, t0_s, t1_s), ...]` from chunk_state.json or equal splits if rendered chunk counts are absent."""
    chunks = [c for c in (sc.get("chunks") or []) if isinstance(c, dict)]
    if not chunks:
        return []
    rdir = Path(getattr(ctx, "renders_dir", None) or (Path(ctx.project_dir) / "work" / "renders"))
    cstate_p = rdir / "chunks" / str(sc.get("id") or "") / "chunk_state.json"
    cst: dict = {}
    if cstate_p.is_file():
        try:
            cst = json.loads(cstate_p.read_text(encoding="utf-8")).get("chunks") or {}
        except Exception:
            cst = {}
    out: list[tuple[str, float, float]] = []
    cur_f = 0
    for i, c in enumerate(chunks, 1):
        cid = str(c.get("id") or f"c{i:02d}")
        nf = int((cst.get(cid) or {}).get("frames") or 0)
        if nf <= 0:
            out = []
            break
        out.append((cid, cur_f / max(1.0, fps), (cur_f + nf) / max(1.0, fps)))
        cur_f += nf
    if out:
        return out
    dur = max(0.5, float(sc.get("duration") or (float(sc.get("end", 0)) - float(sc.get("start", 0))) or 3.0))
    step = dur / len(chunks)
    return [(str(c.get("id") or f"c{i:02d}"), i * step - step, i * step) for i, c in enumerate(chunks, 1)]


def compute_scaled_sample_timestamps(
    duration: float,
    chunk_bounds: list[tuple[str, float, float]] | None = None,
    issues: list[dict] | None = None,
    *,
    min_frames: int = 6,
    max_frames: int = 24,
) -> list[float]:
    """Computes chunk-aware, duration-scaled timestamps (typically ~1 fps within [6, 24] plus Tier-0 spikes)."""
    dur = max(0.5, float(duration or 3.0))
    target = max(min_frames, min(max_frames, int(math.ceil(dur)) + 2))
    if chunk_bounds:
        target = min(max_frames, max(target, len(chunk_bounds) * 3))
    min_gap = min(0.45, dur / max(2.0, target * 1.45))
    lo, hi = min(0.12, dur * 0.1), max(0.15, dur - 0.12)
    picks: list[float] = []

    def _add_t(val: float) -> None:
        t = round(min(max(lo, float(val)), hi), 2)
        if all(abs(t - x) >= min_gap for x in picks):
            picks.append(t)

    for iss in issues or []:
        if iss.get("t0") is not None and len(picks) < max_frames:
            _add_t(float(iss["t0"]))

    for _, cs, ce in chunk_bounds or []:
        c_len = max(0.2, ce - cs)
        off = min(0.22, c_len * 0.2)
        for cand in (cs + off, (cs + ce) * 0.5, ce - off):
            if len(picks) < max_frames:
                _add_t(cand)

    if target >= 2:
        span = max(0.1, hi - lo)
        for idx in range(target):
            if len(picks) >= max_frames:
                break
            _add_t(lo + (span * idx) / max(1, target - 1))

    return sorted(picks)[:max_frames]


def review_strip_path(ctx: Any, sid: str, take_key: str | None = None, take_id: str | None = None) -> Path:
    """Returns canonical dense review strip path under `<project>/work/critique/_review_strips/`."""
    tid = str(take_id or take_id_from_key(take_key) or "active").strip()
    safe_tid = "".join(c if (c.isalnum() or c in "-_") else "_" for c in tid)[:48]
    d = Path(ctx.project_dir) / "work" / "critique" / "_review_strips"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{str(sid).upper()}_{safe_tid}.jpg"


def extract_video_frame(ffmpeg: Path, clip: Path, t_sec: float, dst: Path) -> Path | None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [str(ffmpeg), "-v", "error", "-y", "-ss", f"{max(0.0, float(t_sec)):.2f}", "-i", str(clip), "-frames:v", "1", "-q:v", "3", str(dst)]
    res = subprocess.run(cmd, capture_output=True)
    return dst if res.returncode == 0 and dst.is_file() else None


def _drawtext_font_opt() -> str:
    for cand in (
        Path("C:/Windows/Fonts/arial.ttf"),
        Path("C:/Windows/Fonts/consola.ttf"),
        Path("C:/Windows/Fonts/seguisb.ttf"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    ):
        if cand.is_file():
            esc = str(cand).replace("\\", "/").replace(":", "\\:")
            return f"fontfile='{esc}':"
    return ""


def make_dense_review_strip(
    ffmpeg: Path,
    clip: Path,
    duration: float,
    out_jpg: Path,
    *,
    timestamps: list[float] | None = None,
    chunk_bounds: list[tuple[str, float, float]] | None = None,
    issues: list[dict] | None = None,
    anchor_start: Path | None = None,
    anchor_end: Path | None = None,
    cols: int = 6,
    tile_w: int = 320,
) -> Path | None:
    """Builds a timestamped multi-row filmstrip (with optional anchor comparison frames) in a single ffmpeg pass."""
    if not clip.is_file():
        return None
    ts = timestamps or compute_scaled_sample_timestamps(duration, chunk_bounds=chunk_bounds, issues=issues)
    if not ts:
        return None
    out_jpg.parent.mkdir(parents=True, exist_ok=True)
    dur_lim = max(0.05, float(duration or 3.0) - 0.12)
    tile_h = int(tile_w * 9 // 16)
    font_opt = _drawtext_font_opt()
    entries: list[tuple[list[str], str]] = []

    if anchor_start and anchor_start.is_file():
        entries.append((["-i", str(anchor_start)], "ANCHOR START"))
    issue_ts = [float(i["t0"]) for i in (issues or []) if i.get("t0") is not None]
    for t in ts:
        ch_lbl = next((cid for cid, cs, ce in (chunk_bounds or []) if cs - 0.05 <= t <= ce + 0.05), "")
        flg = " FLAG" if any(abs(t - it) < 0.35 for it in issue_ts) else ""
        t_clamped = min(max(0.0, float(t)), dur_lim)
        entries.append((["-ss", f"{t_clamped:.2f}", "-i", str(clip)], f"{t:.2f}s{' ' + ch_lbl if ch_lbl else ''}{flg}"))
    if anchor_end and anchor_end.is_file():
        entries.append((["-i", str(anchor_end)], "ANCHOR END"))

    if not entries:
        return None

    n_tiles = len(entries)
    eff_cols = max(1, min(cols, n_tiles))
    rows = max(1, math.ceil(n_tiles / eff_cols))
    inputs: list[str] = []
    for in_args, _ in entries:
        inputs.extend(in_args)

    def _run_grid(with_text: bool) -> bool:
        chains: list[str] = []
        tags: list[str] = []
        base_scale = (
            f"trim=end_frame=1,setpts=PTS-STARTPTS,"
            f"scale={tile_w}:-2:force_original_aspect_ratio=decrease,"
            f"pad={tile_w}:{tile_h}:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1,format=yuv420p"
        )
        for i, (_, lbl) in enumerate(entries):
            if with_text and font_opt:
                safe_lbl = "".join(c for c in lbl if c not in "':;[]\\,")
                dt = f",drawbox=x=4:y=4:w=min(iw-8\\,140):h=22:color=black@0.7:t=fill,drawtext={font_opt}text='{safe_lbl}':fontcolor=white:fontsize=14:x=8:y=8"
            else:
                dt = ""
            chains.append(f"[{i}:v]{base_scale}{dt}[t{i}]")
            tags.append(f"[t{i}]")
        fc = ";".join(chains) + f";{''.join(tags)}concat=n={n_tiles}:v=1:a=0,tile={eff_cols}x{rows}:color=black[out]"
        res = subprocess.run(
            [str(ffmpeg), "-y", "-v", "error", *inputs, "-filter_complex", fc, "-map", "[out]", "-frames:v", "1", "-q:v", "4", str(out_jpg)],
            capture_output=True,
        )
        return res.returncode == 0 and out_jpg.is_file() and out_jpg.stat().st_size > 0

    if (font_opt and _run_grid(with_text=True)) or _run_grid(with_text=False):
        return out_jpg
    return None
