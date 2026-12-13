"""Dynamic CRT monitor screen compositing and selective-color post-filtering."""

from __future__ import annotations

import json
import os
import subprocess
import threading
from pathlib import Path
from typing import Any

from .media_utils import _file_sha256, _sha256, probe_video_frames

_CV2_WARNED = False


def get_selective_color_crt_cfg(sc: dict | None, ch: dict | None = None) -> dict[str, Any]:
    """Extracts merged CRT selective-color / screen-insert settings for a scene or chunk."""
    out: dict[str, Any] = {}
    flt = (sc or {}).get("filters") if isinstance((sc or {}).get("filters"), dict) else {}
    crt_raw = flt.get("selective_color_crt")
    if isinstance(crt_raw, dict):
        out.update(crt_raw)
    elif crt_raw:
        out["enabled"] = True
    if "crt_screen_from_start" in (sc or {}):
        out["screen_from_start"] = bool((sc or {}).get("crt_screen_from_start"))
    elif "crt_screen_from_start" in flt:
        out["screen_from_start"] = bool(flt.get("crt_screen_from_start"))
    if isinstance(ch, dict):
        if isinstance(ch.get("selective_color_crt"), dict):
            out.update(ch["selective_color_crt"])
        if "crt_screen_from_start" in ch:
            out["screen_from_start"] = bool(ch.get("crt_screen_from_start"))
    return out


def is_crt_screen_from_start_enabled(sc: dict | None, ch: dict | None = None) -> bool:
    """Returns True when dynamic scene-start screen compositing is enabled on `sc` or `ch`."""
    cfg = get_selective_color_crt_cfg(sc, ch)
    return bool(cfg.get("screen_from_start", False))


def crt_screen_hash_payload(filters_cfg: dict | None) -> dict[str, Any] | None:
    """Returns deterministic hash payload when `screen_from_start` is active (else None to preserve legacy hashes)."""
    if not isinstance(filters_cfg, dict):
        return None
    if not is_crt_screen_from_start_enabled({"filters": filters_cfg}):
        return None
    cfg = get_selective_color_crt_cfg({"filters": filters_cfg})
    return {
        "screen_from_start": True,
        "mask_v": 2,
        "start_sec": round(float(cfg.get("start_sec", 0.0) or 0.0), 3),
        **({"fit": str(cfg["fit"])} if cfg.get("fit") else {}),
        **({"corners": cfg["corners"]} if cfg.get("corners") else {}),
        **({"scanlines": round(float(cfg["scanlines"]), 3)} if "scanlines" in cfg else {}),
    }


def _extract_last_frame_from_clip(ffmpeg: Path, clip_path: Path, out_png: Path) -> bool:
    """Atomically writes the exact final decoded video frame of `clip_path` into `out_png`."""
    n_f = int(probe_video_frames(ffmpeg, clip_path) or 0)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_png.with_name(f".tmp_{os.getpid()}_{threading.get_ident()}_{out_png.name}")
    try:
        if n_f > 0:
            vf = f"select=eq(n\\,{n_f - 1})"
            cmd = [str(ffmpeg), "-y", "-v", "error", "-i", str(clip_path), "-vf", vf, "-frames:v", "1", str(tmp)]
        else:
            cmd = [str(ffmpeg), "-y", "-v", "error", "-sseof", "-0.5", "-i", str(clip_path), "-update", "1", "-frames:v", "1", str(tmp)]
        res = subprocess.run(cmd, capture_output=True)
        if res.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 200:
            tmp.replace(out_png)
            return True
    finally:
        tmp.unlink(missing_ok=True)
    return False


def extract_scene_start_frame(
    ctx: Any,
    sc: dict,
    *,
    anchor_start: Path | None = None,
    overlap_frames: int = 18,
) -> tuple[Path | None, str]:
    """Returns `(start_frame_path, start_sig)` representing exact frame 0 visually for `sc`."""
    from .seamless_chain import _scene_canonical_clip, _upstream_timeline_end_frame, resolve_upstream_clip_and_tail, resolve_upstream_scene

    sid = str(sc.get("id") or "S")
    up_sc = resolve_upstream_scene(ctx, sc)
    if up_sc is not None:
        _, up_clip = _scene_canonical_clip(ctx, up_sc)
        if up_clip is not None and up_clip.is_file():
            max_end_f = _upstream_timeline_end_frame(ctx, up_sc)
            up_sig = f"clip:{_file_sha256(up_clip)}:{max_end_f if max_end_f is not None else 'end'}"
            cache_dir = Path(ctx.renders_dir) / "crt_anchors"
            cached = cache_dir / f"crt_{sid}_start_{_sha256(up_sig)[:12]}.png"
            if cached.is_file() and cached.stat().st_size > 200:
                return cached, up_sig
            _, up_tail = resolve_upstream_clip_and_tail(ctx, up_sc, max(1, int(overlap_frames or 18)))
            src_clip = up_tail if (up_tail is not None and up_tail.is_file()) else up_clip
            if _extract_last_frame_from_clip(Path(ctx.ffmpeg), src_clip, cached):
                for stale in cache_dir.glob(f"crt_{sid}_start_*.png"):
                    if stale != cached:
                        stale.unlink(missing_ok=True)
                return cached, up_sig

    cand_a = anchor_start
    if cand_a is None and sc.get("anchor") and hasattr(ctx, "resolve_anchor_path"):
        _, cand_a = ctx.resolve_anchor_path(sc["anchor"])
    if cand_a is not None and Path(cand_a).is_file():
        return Path(cand_a), f"anchor:{_file_sha256(Path(cand_a))}"
    return None, "none"


def _fit_poly_envelope(t_arr: list[int], z_arr: list[int], side: int) -> Any:
    """Fits a smooth quadratic along a CRT glass edge while rejecting inward pale-cloud dropouts."""
    import numpy as np

    t = np.asarray(t_arr, dtype=np.float64)
    z = np.asarray(z_arr, dtype=np.float64)
    for _ in range(5):
        coef = np.polyfit(t, z, 2)
        diff = (z - np.polyval(coef, t)) * side
        keep = (diff >= -1.5) & (diff <= max(2.0, float(np.percentile(np.abs(diff), 75)) * 1.5))
        if int(keep.sum()) >= 12:
            t, z = t[keep], z[keep]
    return np.polyfit(t, z, 2)


def _intersect_quad_curves(px: Any, py: Any, x0: float, y0: float) -> Any:
    import numpy as np

    x, y = float(x0), float(y0)
    for _ in range(15):
        y = float(np.polyval(py, x))
        x = float(np.polyval(px, y))
    return np.array([x, y], dtype=np.float64)


def _detect_crt_screen_geometry(tmpl_bgr: Any, crt_cfg: dict | None = None) -> dict[str, Any] | None:
    """Detects curved CRT aperture (Coons 4-curve boundary + clean interior mask) on monochrome anchor."""
    import cv2
    import numpy as np

    H, W = tmpl_bgr.shape[:2]
    explicit_corners = (crt_cfg or {}).get("corners")
    if isinstance(explicit_corners, (list, tuple)) and len(explicit_corners) == 4:
        pts = np.asarray(explicit_corners, dtype=np.float64)
        TL, TR, BR, BL = pts[0], pts[1], pts[2], pts[3]
        p_top = np.polyfit([TL[0], 0.5 * (TL[0] + TR[0]), TR[0]], [TL[1], 0.5 * (TL[1] + TR[1]), TR[1]], 2)
        p_bot = np.polyfit([BL[0], 0.5 * (BL[0] + BR[0]), BR[0]], [BL[1], 0.5 * (BL[1] + BR[1]), BR[1]], 2)
        p_left = np.polyfit([TL[1], 0.5 * (TL[1] + BL[1]), BL[1]], [TL[0], 0.5 * (TL[0] + BL[0]), BL[0]], 2)
        p_right = np.polyfit([TR[1], 0.5 * (TR[1] + BR[1]), BR[1]], [TR[0], 0.5 * (TR[0] + BR[0]), BR[0]], 2)
        mask_fill = np.zeros((H, W), dtype=np.uint8)
        cv2.fillConvexPoly(mask_fill, pts.astype(np.int32), 255)
        return {"TL": TL, "TR": TR, "BL": BL, "BR": BR, "p_top": p_top, "p_bot": p_bot, "p_left": p_left, "p_right": p_right, "filled": mask_fill}

    hsv = cv2.cvtColor(tmpl_bgr, cv2.COLOR_BGR2HSV)
    sat, val = hsv[:, :, 1].astype(np.float32), hsv[:, :, 2].astype(np.float32)
    # Use a crisp vivid seed before connected components so faint chrome bezel reflections
    # outside the dark rubber CRT gasket can never bridge into the screen aperture.
    mask = ((sat > 38) & (val > 55)).astype(np.uint8) * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)))
    num, labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    if num <= 1:
        return None
    best = max(range(1, num), key=lambda i: int(stats[i, cv2.CC_STAT_AREA]))
    if int(stats[best, cv2.CC_STAT_AREA]) < max(400, int(W * H * 0.01)):
        return None
    comp = (labels == best).astype(np.uint8) * 255
    cnts, _ = cv2.findContours(comp, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not cnts:
        return None
    filled = np.zeros_like(comp)
    cv2.drawContours(filled, cnts, -1, 255, thickness=cv2.FILLED)

    # Expand gently into desaturated inner glass edges, stopping strictly at the dark inner gasket (val <= 45)
    bright_glass = (val > 45).astype(np.uint8) * 255
    k3 = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    grown = filled.copy()
    for _ in range(5):
        grown = cv2.bitwise_and(cv2.dilate(grown, k3), bright_glass)
    cnts2, _ = cv2.findContours(grown, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not cnts2:
        return None
    filled2 = np.zeros_like(comp)
    cv2.drawContours(filled2, cnts2, -1, 255, thickness=cv2.FILLED)
    filled_clean = cv2.medianBlur(filled2, 7)

    ys, xs = np.where(filled_clean > 0)
    if len(xs) < 100:
        return None
    x_lo, x_hi = int(xs.min()), int(xs.max())
    y_lo, y_hi = int(ys.min()), int(ys.max())
    bw, bh = x_hi - x_lo, y_hi - y_lo
    if bw < 20 or bh < 20:
        return None

    col_x, col_yt, col_yb = [], [], []
    for x in range(x_lo + max(1, int(0.08 * bw)), x_hi - max(1, int(0.08 * bw)) + 1):
        y_col = np.where(filled_clean[:, x] > 0)[0]
        if len(y_col) > bh * 0.45:
            col_x.append(x)
            col_yt.append(int(y_col[0]))
            col_yb.append(int(y_col[-1]))

    row_y, row_xl, row_xr = [], [], []
    for y in range(y_lo + max(1, int(0.10 * bh)), y_hi - max(1, int(0.10 * bh)) + 1):
        x_row = np.where(filled_clean[y, :] > 0)[0]
        if len(x_row) > bw * 0.45:
            row_y.append(y)
            row_xl.append(int(x_row[0]))
            row_xr.append(int(x_row[-1]))

    if len(col_x) < 6 or len(row_y) < 6:
        return None

    p_top = _fit_poly_envelope(col_x, col_yt, side=-1)
    p_bot = _fit_poly_envelope(col_x, col_yb, side=+1)
    p_left = _fit_poly_envelope(row_y, row_xl, side=-1)
    p_right = _fit_poly_envelope(row_y, row_xr, side=+1)
    TL = _intersect_quad_curves(p_left, p_top, x_lo, y_lo)
    TR = _intersect_quad_curves(p_right, p_top, x_hi, y_lo)
    BL = _intersect_quad_curves(p_left, p_bot, x_lo, y_hi)
    BR = _intersect_quad_curves(p_right, p_bot, x_hi, y_hi)
    return {
        "TL": TL, "TR": TR, "BL": BL, "BR": BR,
        "p_top": p_top, "p_bot": p_bot, "p_left": p_left, "p_right": p_right,
        "filled": filled_clean,
    }


def composite_crt_screen_into_anchor(
    tmpl_path: Path,
    src_img_path: Path,
    out_path: Path,
    crt_cfg: dict | None = None,
) -> bool:
    """Composites `src_img_path` onto curved monochrome CRT monitor aperture in `tmpl_path`."""
    global _CV2_WARNED
    try:
        import cv2
        import numpy as np
    except ImportError:
        if not _CV2_WARNED:
            _CV2_WARNED = True
            print("[CRT Anchor] OpenCV/NumPy unavailable in this Python env; keeping template anchor_end.", flush=True)
        return False

    tmpl_bgr = cv2.imread(str(tmpl_path))
    src_bgr = cv2.imread(str(src_img_path))
    if tmpl_bgr is None or src_bgr is None:
        return False

    geom = _detect_crt_screen_geometry(tmpl_bgr, crt_cfg=crt_cfg)
    if geom is None:
        return False

    H, W = tmpl_bgr.shape[:2]
    TL, TR, BL, BR = geom["TL"], geom["TR"], geom["BL"], geom["BR"]
    p_top, p_bot, p_left, p_right = geom["p_top"], geom["p_bot"], geom["p_left"], geom["p_right"]
    gx0 = max(0, int(min(TL[0], BL[0]) - 30))
    gx1 = min(W, int(max(TR[0], BR[0]) + 30))
    gy0 = max(0, int(min(TL[1], TR[1]) - 30))
    gy1 = min(H, int(max(BL[1], BR[1]) + 30))

    yy, xx = np.mgrid[gy0:gy1, gx0:gx1].astype(np.float64)
    m_h = cv2.getPerspectiveTransform(
        np.float32([TL, TR, BR, BL]),
        np.float32([[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]]),
    )
    pts = np.stack([xx, yy, np.ones_like(xx)], axis=-1)
    uvw = pts @ m_h.T
    u = uvw[:, :, 0] / np.maximum(1e-6, uvw[:, :, 2])
    v = uvw[:, :, 1] / np.maximum(1e-6, uvw[:, :, 2])

    for _ in range(5):
        tx = TL[0] + (TR[0] - TL[0]) * u
        bx = BL[0] + (BR[0] - BL[0]) * u
        ly = TL[1] + (BL[1] - TL[1]) * v
        ry = TR[1] + (BR[1] - TR[1]) * v
        ty = np.polyval(p_top, tx)
        by = np.polyval(p_bot, bx)
        lx = np.polyval(p_left, ly)
        rx = np.polyval(p_right, ry)
        lin_x = (1 - u) * (1 - v) * TL[0] + u * (1 - v) * TR[0] + (1 - u) * v * BL[0] + u * v * BR[0]
        lin_y = (1 - u) * (1 - v) * TL[1] + u * (1 - v) * TR[1] + (1 - u) * v * BL[1] + u * v * BR[1]
        sx = (1 - u) * lx + u * rx + (1 - v) * tx + v * bx - lin_x
        sy = (1 - u) * ly + u * ry + (1 - v) * ty + v * by - lin_y
        du_scale = (1.0 - v) * (TR[0] - TL[0]) + v * (BR[0] - BL[0])
        dv_scale = (1.0 - u) * (BL[1] - TL[1]) + u * (BR[1] - TR[1])
        u = u + (xx - sx) / np.maximum(1.0, du_scale)
        v = v + (yy - sy) / np.maximum(1.0, dv_scale)

    sH, sW = src_bgr.shape[:2]
    crt_w = 0.5 * (float(np.linalg.norm(TR - TL)) + float(np.linalg.norm(BR - BL)))
    crt_h = 0.5 * (float(np.linalg.norm(BL - TL)) + float(np.linalg.norm(BR - TR)))
    crt_ar = crt_w / max(1.0, crt_h)
    src_ar = float(sW) / max(1.0, float(sH))
    fit_mode = str((crt_cfg or {}).get("fit") or "hybrid").strip().lower()
    if fit_mode == "stretch":
        crop_w = float(sW)
    elif fit_mode == "cover":
        crop_w = min(float(sW), float(sH) * crt_ar)
    else:
        eff_ar = crt_ar + (src_ar - crt_ar) * 0.25
        crop_w = min(float(sW), float(sH) * eff_ar)
    cx0 = (float(sW) - crop_w) * 0.5
    map_x = (cx0 + u * crop_w).astype(np.float32)
    map_y = (v * float(sH)).astype(np.float32)
    warped = cv2.remap(src_bgr, map_x, map_y, interpolation=cv2.INTER_AREA, borderMode=cv2.BORDER_REPLICATE).astype(np.float32)

    r_max = np.maximum(np.abs(u - 0.5) * 2.0, np.abs(v - 0.5) * 2.0)
    corner_r = (np.power(np.abs(u - 0.5) * 2.0, 22) + np.power(np.abs(v - 0.5) * 2.0, 22)) ** (1.0 / 22.0)
    alpha_uv = np.clip((1.004 - corner_r) / 0.015, 0.0, 1.0)

    vig_s = float((crt_cfg or {}).get("vignette", 0.26))
    scan_s = float((crt_cfg or {}).get("scanlines", 0.05))
    glare_s = float((crt_cfg or {}).get("glare", 20.0))
    vignette = 1.0 - vig_s * np.clip((r_max - 0.74) / 0.27, 0.0, 1.0) ** 1.7
    scan = 1.0 - scan_s * (0.5 - 0.5 * np.cos(2.0 * np.pi * v * 115.0))
    glare = glare_s * np.exp(-((v - 0.11) / 0.095) ** 2) * (0.35 + 0.65 * np.exp(-((u - 0.5) / 0.42) ** 2))
    warped = np.clip(warped * (vignette * scan)[:, :, None] + glare[:, :, None], 0.0, 255.0)

    grey_chassis = bool((crt_cfg or {}).get("bezel_greyscale_chassis", True))
    if grey_chassis:
        base = cv2.cvtColor(cv2.cvtColor(tmpl_bgr, cv2.COLOR_BGR2GRAY), cv2.COLOR_GRAY2BGR).astype(np.float32)
    else:
        base = tmpl_bgr.astype(np.float32)
    out = base.copy()
    a3 = alpha_uv[:, :, None]
    out[gy0:gy1, gx0:gx1] = warped * a3 + base[gy0:gy1, gx0:gx1] * (1.0 - a3)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(f".tmp_{os.getpid()}_{threading.get_ident()}_{out_path.name}")
    try:
        ok = cv2.imwrite(str(tmp), np.clip(out, 0, 255).astype(np.uint8), [cv2.IMWRITE_JPEG_QUALITY, 96])
        if ok and tmp.is_file() and tmp.stat().st_size > 1000:
            tmp.replace(out_path)
            return True
    finally:
        tmp.unlink(missing_ok=True)
    return False


def resolve_dynamic_crt_anchor_end(
    ctx: Any,
    sc: dict,
    tmpl_end: Path | None,
    *,
    ch: dict | None = None,
    anchor_start: Path | None = None,
    overlap_frames: int = 18,
) -> Path | None:
    """Resolves derived `anchor_end` with `sc`'s start image composited onto the CRT monitor when enabled."""
    if tmpl_end is None or not Path(tmpl_end).is_file() or not is_crt_screen_from_start_enabled(sc, ch):
        return tmpl_end
    start_img, start_sig = extract_scene_start_frame(ctx, sc, anchor_start=anchor_start, overlap_frames=overlap_frames)
    if start_img is None or not start_img.is_file():
        return tmpl_end
    crt_cfg = get_selective_color_crt_cfg(sc, ch)
    key = _sha256({"v": 2, "tmpl": _file_sha256(Path(tmpl_end)), "src": start_sig, "cfg": crt_cfg})[:12]
    sid = str(sc.get("id") or "S")
    cache_dir = Path(ctx.renders_dir) / "crt_anchors"
    derived = cache_dir / f"crt_{sid}_{Path(tmpl_end).stem}_{key}.jpg"
    if derived.is_file() and derived.stat().st_size > 1000:
        return derived
    if composite_crt_screen_into_anchor(Path(tmpl_end), start_img, derived, crt_cfg=crt_cfg):
        for stale in cache_dir.glob(f"crt_{sid}_{Path(tmpl_end).stem}_*.jpg"):
            if stale != derived:
                stale.unlink(missing_ok=True)
        return derived
    return tmpl_end


def maybe_refresh_task_dynamic_crt_end(ctx: Any, sc: dict, t: dict) -> None:
    """Refreshes unchunked task `image_end` with freshly rendered upstream start frame when configured."""
    if not sc or sc.get("chunks") or not is_crt_screen_from_start_enabled(sc):
        return
    raw_end = sc.get("anchor_end")
    if not raw_end or not hasattr(ctx, "resolve_anchor_path"):
        return
    _, tmpl_end = ctx.resolve_anchor_path(raw_end)
    if not tmpl_end.is_file():
        return
    _, a_start = ctx.resolve_anchor_path(sc.get("anchor", "")) if sc.get("anchor") else ("", None)
    eff_end = resolve_dynamic_crt_anchor_end(
        ctx, sc, tmpl_end, anchor_start=a_start, overlap_frames=int(t.get("sliding_window_overlap") or 18),
    )
    if eff_end is not None and eff_end.is_file():
        t["image_end"] = str(eff_end)
        if t.get("video_source"):
            t["image_prompt_type"] = "VE"


def apply_selective_color_crt_video(
    ffmpeg: Path,
    out_mp4: Path,
    crt_cfg: dict | bool | None,
    fps: float = 24.0,
) -> bool:
    """Enforces greyscale monochrome outside the CRT screen aperture while preserving full-screen pullback start."""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return False

    cfg_d = crt_cfg if isinstance(crt_cfg, dict) else {}
    start_sec = float(cfg_d.get("start_sec", 0.0) or 0.0)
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
    bw, bh = max(8, int(W * 0.05)), max(8, int(H * 0.05))
    k_open = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    k_close = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (19, 19))
    k_dil = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    prev_center = (W * 0.5, H * 0.48)
    fi = 0
    try:
        while True:
            ok, bgr = cap.read()
            if not ok:
                break
            if fi >= start_f:
                hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
                sat, val, hue = hsv[:, :, 1], hsv[:, :, 2], hsv[:, :, 0]
                b_sat = np.concatenate([sat[:bh, :].reshape(-1), sat[-bh:, :].reshape(-1), sat[:, :bw].reshape(-1), sat[:, -bw:].reshape(-1)])
                edge_color_frac = float((b_sat > 58).mean())
                if edge_color_frac <= 0.25:
                    sat_thr = min(120.0, max(55.0, float(np.percentile(b_sat, 85)) + 18.0))
                    cand = ((val > 45) & (sat > sat_thr) & (hue >= 4) & (hue <= 145)).astype(np.uint8)
                    if int(cand.sum()) < int(W * H * 0.012) and float((b_sat > 32).mean()) <= 0.08:
                        cand = ((val > 40) & (sat > 34) & (hue >= 4) & (hue <= 145)).astype(np.uint8)
                    cand = cv2.morphologyEx(cand, cv2.MORPH_OPEN, k_open)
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
                    skip_desat = False
                    if best_lbl > 0:
                        x_c, y_c, w_c, h_c, area_c = [int(v) for v in stats[best_lbl]]
                        touches = int(x_c <= 2) + int(y_c <= 2) + int(x_c + w_c >= W - 2) + int(y_c + h_c >= H - 2)
                        if touches >= 3 or (area_c >= W * H * 0.78 and float((b_sat > 24).mean()) > 0.15):
                            skip_desat = True
                        else:
                            comp = (labels == best_lbl).astype(np.uint8) * 255
                            cnts, _ = cv2.findContours(comp, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
                            cv2.drawContours(mask, cnts, -1, 255, thickness=cv2.FILLED)
                            mask = cv2.dilate(mask, k_dil)
                            prev_center = tuple(centroids[best_lbl])
                    if not skip_desat:
                        alpha = cv2.GaussianBlur(mask.astype(np.float32) / 255.0, (7, 7), 1.8)[:, :, None]
                        gray = cv2.cvtColor(cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY), cv2.COLOR_GRAY2BGR)
                        bgr = (bgr.astype(np.float32) * alpha + gray.astype(np.float32) * (1.0 - alpha)).astype(np.uint8)
            if proc.stdin:
                proc.stdin.write(bgr.tobytes())
            fi += 1
    finally:
        cap.release()
        if proc.stdin:
            proc.stdin.close()
    rc = proc.wait()
    if rc == 0 and tmp_raw_v.is_file() and tmp_raw_v.stat().st_size > 1000:
        tmp_raw_v.replace(out_mp4)
        return True
    tmp_raw_v.unlink(missing_ok=True)
    return False
