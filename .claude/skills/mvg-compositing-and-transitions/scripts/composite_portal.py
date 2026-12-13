#!/usr/bin/env python3
"""Reusable portal/window/mirror/screen compositing CLI for MVG anchors and transitions.

Supports:
  - Flat 4-point perspective homography (`--corners x1,y1;x2,y2;x3,y3;x4,y4`, pixels or 0..1 normalized)
  - Optional automatic bright/dark aperture quad detection inside an ROI (`--auto-aperture bright|dark`)
  - Optional curved-bezel CRT compositing via `work/pipeline/crt_screen.py` (`--curved`)
  - Foreground dark-mullion / frame preservation (`--keep-dark-mullions`) and explicit alpha mask (`--mask`)
  - Glass reflection / rain streak screen-blend overlay (`--glass-reflect`), recessed edge vignette,
    monochrome enforcement, tone/black-level matching, subtle film grain, and optional CRT scanlines
  - Direct frame extraction from a rendered scene clip (`--source-time <sec>`)
  - Automatic 3-panel visual QA sheet (`--preview`) and timestamped backup on overwrite

Run with the Wan2GP/Pinokio Python environment (which includes cv2 + numpy), e.g.:
  D:\\pinokio\\api\\wan.git\\app\\venv\\Scripts\\python.exe .agents/skills/mvg-compositing-and-transitions/scripts/composite_portal.py ...
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent.parent.parent.parent
WORK_DIR = WORKSPACE_ROOT / "work"
if str(WORK_DIR) not in sys.path:
    sys.path.insert(0, str(WORK_DIR))


def _ensure_cv2():
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore
        return cv2, np
    except ImportError as exc:
        cfg_bat = WORKSPACE_ROOT / "config.local.bat"
        hint = "Use your Wan2GP venv Python (with opencv-python and numpy installed)."
        if cfg_bat.is_file():
            for line in cfg_bat.read_text(encoding="utf-8", errors="ignore").splitlines():
                if "PINOKIO_PY=" in line:
                    py_val = line.split("PINOKIO_PY=", 1)[1].strip().strip('"')
                    if py_val:
                        hint = f"Re-run using: {py_val} {' '.join(sys.argv)}"
                        break
        raise SystemExit(f"[composite_portal] OpenCV/NumPy unavailable ({exc}).\n{hint}")


def _parse_corners(raw: str, width: int, height: int) -> list[tuple[float, float]]:
    parts = [p.strip() for p in raw.replace("|", ";").split(";") if p.strip()]
    if len(parts) != 4:
        raise ValueError(f"Expected 4 corner pairs 'x1,y1;x2,y2;x3,y3;x4,y4', got {len(parts)}")
    pts: list[tuple[float, float]] = []
    for p in parts:
        xy = [c.strip() for c in p.split(",")]
        if len(xy) != 2:
            raise ValueError(f"Invalid corner '{p}' (expected x,y)")
        x, y = float(xy[0]), float(xy[1])
        if 0.0 <= x <= 1.0 and 0.0 <= y <= 1.0:
            x *= width
            y *= height
        pts.append((x, y))
    return pts


def _parse_roi(raw: str, width: int, height: int) -> tuple[int, int, int, int]:
    vals = [float(v.strip()) for v in raw.split(",") if v.strip()]
    if len(vals) != 4:
        raise ValueError("--roi must be 'x0,y0,x1,y1' (pixels or 0..1 normalized)")
    if all(0.0 <= v <= 1.0 for v in vals):
        x0, y0, x1, y1 = int(vals[0] * width), int(vals[1] * height), int(vals[2] * width), int(vals[3] * height)
    else:
        x0, y0, x1, y1 = int(vals[0]), int(vals[1]), int(vals[2]), int(vals[3])
    return max(0, x0), max(0, y0), min(width, x1), min(height, y1)


def _order_quad_pts(pts_arr, np):
    pts = np.asarray(pts_arr, dtype=np.float32).reshape(4, 2)
    s = pts.sum(axis=1)
    d = np.diff(pts, axis=1).reshape(-1)
    return [
        tuple(float(v) for v in pts[np.argmin(s)]),  # TL
        tuple(float(v) for v in pts[np.argmin(d)]),  # TR
        tuple(float(v) for v in pts[np.argmax(s)]),  # BR
        tuple(float(v) for v in pts[np.argmax(d)]),  # BL
    ]


def _detect_aperture_quad(
    plate_bgr, mode: str, roi: tuple[int, int, int, int] | None, thresh: int | None, cv2, np
) -> tuple[list[tuple[float, float]], Any]:
    H, W = plate_bgr.shape[:2]
    x0, y0, x1, y1 = roi if roi else (int(0.06 * W), int(0.06 * H), int(0.94 * W), int(0.94 * H))
    gray = cv2.cvtColor(plate_bgr, cv2.COLOR_BGR2GRAY)
    sub = gray[y0:y1, x0:x1]
    if thresh is None:
        flag = cv2.THRESH_BINARY if mode == "bright" else cv2.THRESH_BINARY_INV
        _, bw = cv2.threshold(sub, 0, 255, flag + cv2.THRESH_OTSU)
    else:
        flag = cv2.THRESH_BINARY if mode == "bright" else cv2.THRESH_BINARY_INV
        _, bw = cv2.threshold(sub, int(thresh), 255, flag)

    k_close = cv2.getStructuringElement(cv2.MORPH_RECT, (max(7, int(W * 0.01)), max(7, int(H * 0.01))))
    bw = cv2.morphologyEx(bw, cv2.MORPH_CLOSE, k_close)
    bw = cv2.morphologyEx(bw, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5)))
    cnts, _ = cv2.findContours(bw, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not cnts:
        raise RuntimeError("Auto-aperture failed to find any candidate region; supply --corners explicitly.")
    cx_t, cy_t = (x1 - x0) * 0.5, (y1 - y0) * 0.5
    best_c = max(
        cnts,
        key=lambda c: cv2.contourArea(c)
        / (1.0 + 0.002 * abs(cv2.boundingRect(c)[0] + cv2.boundingRect(c)[2] * 0.5 - cx_t)
           + 0.002 * abs(cv2.boundingRect(c)[1] + cv2.boundingRect(c)[3] * 0.5 - cy_t)),
    )
    peri = cv2.arcLength(best_c, True)
    approx = cv2.approxPolyDP(best_c, 0.025 * peri, True)
    bx, by, bw_w, bw_h = cv2.boundingRect(best_c)
    if len(approx) == 4:
        quad_local = approx.reshape(4, 2).astype(np.float32)
    else:
        quad_local = np.float32([[bx, by], [bx + bw_w, by], [bx + bw_w, by + bw_h], [bx, by + bw_h]])
    quad_local[:, 0] += x0
    quad_local[:, 1] += y0
    ordered = _order_quad_pts(quad_local, np)
    bbox_quad = _order_quad_pts(
        np.float32([[bx + x0, by + y0], [bx + bw_w + x0, by + y0], [bx + bw_w + x0, by + bw_h + y0], [bx + x0, by + bw_h + y0]]),
        np,
    )

    full_mask = np.zeros((H, W), dtype=np.uint8)
    best_shifted = best_c.copy()
    best_shifted[:, 0, 0] += x0
    best_shifted[:, 0, 1] += y0
    cv2.drawContours(full_mask, [best_shifted], -1, 255, thickness=-1)
    return ordered, full_mask, bbox_quad


def _extract_video_frame(video_path: Path, time_s: float, out_png: Path) -> Path:
    from pipeline.media_utils import resolve_ffmpeg_path

    ffmpeg = resolve_ffmpeg_path(WORKSPACE_ROOT, "", None)
    cmd = [
        str(ffmpeg), "-y", "-v", "error",
        "-ss", f"{max(0.0, float(time_s)):.4f}",
        "-i", str(video_path),
        "-frames:v", "1",
        str(out_png),
    ]
    subprocess.run(cmd, check=True)
    if not out_png.is_file() or out_png.stat().st_size < 200:
        raise RuntimeError(f"Failed to extract frame at t={time_s}s from {video_path}")
    return out_png


def _crop_source_for_fit(
    src_bgr, dst_ar: float, fit: str, zoom: float, shift_x: float, shift_y: float, cv2
):
    sH, sW = src_bgr.shape[:2]
    src_ar = float(sW) / max(1.0, float(sH))
    fit_l = (fit or "cover").strip().lower()
    if fit_l == "stretch":
        crop_w, crop_h = float(sW), float(sH)
    elif fit_l == "contain":
        if src_ar > dst_ar:
            new_h = int(round(sW / max(1e-4, dst_ar)))
            pad = max(0, (new_h - sH) // 2)
            src_bgr = cv2.copyMakeBorder(src_bgr, pad, new_h - sH - pad, 0, 0, cv2.BORDER_CONSTANT, value=(0, 0, 0))
        else:
            new_w = int(round(sH * dst_ar))
            pad = max(0, (new_w - sW) // 2)
            src_bgr = cv2.copyMakeBorder(src_bgr, 0, 0, pad, new_w - sW - pad, cv2.BORDER_CONSTANT, value=(0, 0, 0))
        sH, sW = src_bgr.shape[:2]
        crop_w, crop_h = float(sW), float(sH)
    else:
        eff_ar = dst_ar if fit_l == "cover" else (dst_ar + (src_ar - dst_ar) * 0.25)
        if src_ar >= eff_ar:
            crop_h, crop_w = float(sH), float(sH) * eff_ar
        else:
            crop_w, crop_h = float(sW), float(sW) / max(1e-4, eff_ar)

    z = max(1.0, float(zoom or 1.0))
    crop_w /= z
    crop_h /= z
    cx = sW * 0.5 + float(shift_x or 0.0) * sW
    cy = sH * 0.5 + float(shift_y or 0.0) * sH
    x0 = int(round(max(0.0, min(sW - crop_w, cx - crop_w * 0.5))))
    y0 = int(round(max(0.0, min(sH - crop_h, cy - crop_h * 0.5))))
    x1 = max(x0 + 2, min(sW, int(round(x0 + crop_w))))
    y1 = max(y0 + 2, min(sH, int(round(y0 + crop_h))))
    return src_bgr[y0:y1, x0:x1]


def _backup_if_needed(out_path: Path, backup_dir: Path | None) -> Path | None:
    if not out_path.is_file() or backup_dir is None:
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    dst = backup_dir / f"{out_path.stem}_{ts}{out_path.suffix}"
    shutil.copy2(str(out_path), str(dst))
    return dst


def composite_flat_portal(
    plate_bgr,
    src_bgr,
    corners: list[tuple[float, float]],
    *,
    aperture_mask=None,
    explicit_mask_path: Path | None = None,
    fit: str = "cover",
    zoom: float = 1.0,
    shift_x: float = 0.0,
    shift_y: float = 0.0,
    inset_px: float = 0.0,
    feather_px: float = 3.0,
    keep_dark_mullions: int | None = None,
    mullion_erode: int = 0,
    glass_reflect: float = 0.18,
    vignette: float = 0.25,
    monochrome: bool = False,
    gain: float = 1.0,
    gamma: float = 1.0,
    black_lift: float = 0.0,
    grain: float = 0.015,
    scanlines: float = 0.0,
    seed: int = 42,
    cv2=None,
    np=None,
) -> tuple[Any, Any, dict[str, Any]]:
    H, W = plate_bgr.shape[:2]
    quad = np.float32(corners)
    top_w = float(np.linalg.norm(quad[1] - quad[0]))
    bot_w = float(np.linalg.norm(quad[2] - quad[3]))
    left_h = float(np.linalg.norm(quad[3] - quad[0]))
    right_h = float(np.linalg.norm(quad[2] - quad[1]))
    dst_w = max(16.0, 0.5 * (top_w + bot_w))
    dst_h = max(16.0, 0.5 * (left_h + right_h))
    dst_ar = dst_w / dst_h

    cropped = _crop_source_for_fit(src_bgr, dst_ar, fit, zoom, shift_x, shift_y, cv2)
    cH, cW = cropped.shape[:2]
    src_quad = np.float32([[0.0, 0.0], [cW - 1.0, 0.0], [cW - 1.0, cH - 1.0], [0.0, cH - 1.0]])
    H_mat = cv2.getPerspectiveTransform(src_quad, quad)
    warped = cv2.warpPerspective(
        cropped, H_mat, (W, H), flags=cv2.INTER_AREA if (cW > dst_w) else cv2.INTER_LANCZOS4,
        borderMode=cv2.BORDER_REPLICATE,
    ).astype(np.float32)

    if monochrome:
        lum = cv2.cvtColor(np.clip(warped, 0, 255).astype(np.uint8), cv2.COLOR_BGR2GRAY).astype(np.float32)
        warped = np.stack([lum, lum, lum], axis=-1)

    if abs(gamma - 1.0) > 1e-3:
        warped = np.power(np.clip(warped / 255.0, 0.0, 1.0), float(gamma)) * 255.0
    if abs(gain - 1.0) > 1e-3 or abs(black_lift) > 1e-3:
        warped = warped * float(gain) + float(black_lift) * 255.0

    # Base portal mask (exact contour shape when provided, otherwise convex quad)
    poly_mask = np.zeros((H, W), dtype=np.uint8)
    cv2.fillConvexPoly(poly_mask, np.round(quad).astype(np.int32), 255)
    base_mask = aperture_mask.copy() if aperture_mask is not None else poly_mask

    if inset_px > 0:
        k_in = max(3, int(round(inset_px)) * 2 + 1)
        base_mask = cv2.erode(base_mask, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k_in, k_in)))
    elif inset_px < 0:
        k_out = max(3, int(round(-inset_px)) * 2 + 1)
        base_mask = cv2.dilate(base_mask, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k_out, k_out)))
        poly_mask = cv2.dilate(poly_mask, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k_out, k_out)))

    if explicit_mask_path and explicit_mask_path.is_file():
        m_img = cv2.imread(str(explicit_mask_path), cv2.IMREAD_GRAYSCALE)
        if m_img is None:
            raise RuntimeError(f"Failed to read mask image: {explicit_mask_path}")
        if m_img.shape[:2] != (H, W):
            m_img = cv2.resize(m_img, (W, H), interpolation=cv2.INTER_LINEAR)
        alpha = (m_img.astype(np.float32) / 255.0) * (base_mask.astype(np.float32) / 255.0)
    else:
        alpha = base_mask.astype(np.float32) / 255.0

    # Optionally preserve dark window mullions / bars from the foreground plate
    if keep_dark_mullions is not None and keep_dark_mullions > 0:
        plate_gray = cv2.cvtColor(plate_bgr, cv2.COLOR_BGR2GRAY)
        mullion_bin = ((plate_gray < int(keep_dark_mullions)) & (base_mask > 0)).astype(np.uint8) * 255
        if mullion_erode > 0:
            ke = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (mullion_erode * 2 + 1, mullion_erode * 2 + 1))
            mullion_bin = cv2.erode(mullion_bin, ke)
        # Drop tiny isolated noise speckles (< 0.02% of portal area)
        num_lbl, labels, stats, _ = cv2.connectedComponentsWithStats(mullion_bin, connectivity=8)
        min_area = max(12, int(dst_w * dst_h * 0.0002))
        clean_mullion = np.zeros_like(mullion_bin)
        for lbl in range(1, num_lbl):
            if stats[lbl, cv2.CC_STAT_AREA] >= min_area:
                clean_mullion[labels == lbl] = 255
        if feather_px > 0:
            kf = max(3, int(round(feather_px)) * 2 + 1)
            m_soft = cv2.GaussianBlur(clean_mullion.astype(np.float32) / 255.0, (kf, kf), 0)
        else:
            m_soft = clean_mullion.astype(np.float32) / 255.0
        alpha = alpha * (1.0 - np.clip(m_soft, 0.0, 1.0))

    if feather_px > 0:
        kf = max(3, int(round(feather_px)) * 2 + 1)
        alpha = cv2.GaussianBlur(alpha.astype(np.float32), (kf, kf), 0)
        # Keep strict 0 outside slightly dilated poly so nothing leaks into exterior stonework
        outer_clip = cv2.dilate(poly_mask, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3)))
        alpha = np.where(outer_clip > 0, np.clip(alpha, 0.0, 1.0), 0.0)

    # Recessed edge shadow / vignette inside the portal
    if vignette > 0.001:
        dist = cv2.distanceTransform((base_mask > 0).astype(np.uint8), cv2.DIST_L2, 5)
        edge_span = max(8.0, min(dst_w, dst_h) * 0.09)
        vig_factor = 1.0 - float(vignette) * np.clip(1.0 - dist / edge_span, 0.0, 1.0) ** 1.6
        warped *= vig_factor[:, :, None]

    # Subtle CRT scanlines if requested
    if scanlines > 0.001:
        yy = np.arange(H, dtype=np.float32)[:, None]
        sl = 1.0 - float(scanlines) * (0.5 + 0.5 * np.sin(yy * np.pi))
        warped *= sl[:, :, None]

    # Subtle glass reflections / rain streaks from the original exterior window pane
    plate_f = plate_bgr.astype(np.float32)
    if glass_reflect > 0.001:
        p_gray = cv2.cvtColor(plate_bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)
        in_vals = p_gray[base_mask > 0]
        if in_vals.size > 100:
            p_med = float(np.median(in_vals))
            # Extract bright rain streaks & specular glare above local pane median
            glare = np.clip((p_gray - p_med) / max(25.0, 255.0 - p_med), 0.0, 1.0)
            glare_blur = cv2.GaussianBlur(glare, (5, 5), 0)
            streak_boost = np.clip(glare * 0.75 + glare_blur * 0.45, 0.0, 1.0)
            # Soft screen-blend reflection layer
            refl_l = streak_boost * float(glass_reflect) * 210.0
            warped = 255.0 - ((255.0 - np.clip(warped, 0, 255)) * (255.0 - refl_l[:, :, None]) / 255.0)

    # Subtle film grain matching 35mm monochrome texture
    if grain > 0.001:
        rng = np.random.default_rng(int(seed))
        noise = rng.normal(0.0, float(grain) * 255.0, size=(H, W, 1)).astype(np.float32)
        if not monochrome:
            noise = np.repeat(noise, 3, axis=2)
        warped = warped + noise

    warped = np.clip(warped, 0.0, 255.0)
    out = plate_f * (1.0 - alpha[:, :, None]) + warped * alpha[:, :, None]
    out_u8 = np.clip(out, 0.0, 255.0).astype(np.uint8)
    if monochrome:
        g_out = cv2.cvtColor(out_u8, cv2.COLOR_BGR2GRAY)
        out_u8 = cv2.cvtColor(g_out, cv2.COLOR_GRAY2BGR)

    meta = {
        "plate_size": [W, H],
        "corners": [[round(x, 1), round(y, 1)] for x, y in corners],
        "portal_size": [round(dst_w, 1), round(dst_h, 1)],
        "portal_aspect": round(dst_ar, 3),
        "portal_coverage_pct": round(float(np.mean(alpha > 0.5) * 100.0), 2),
    }
    return out_u8, alpha, meta


def _write_qa_preview(plate_bgr, out_bgr, corners, alpha, preview_path: Path, cv2, np) -> None:
    H, W = plate_bgr.shape[:2]
    # Panel 1: plate with green outline + red translucent portal mask
    p1 = plate_bgr.copy()
    red = np.zeros_like(p1)
    red[:, :, 2] = 255
    p1 = np.clip(p1.astype(np.float32) * (1.0 - 0.30 * alpha[:, :, None]) + red * (0.30 * alpha[:, :, None]), 0, 255).astype(np.uint8)
    pts_i = np.round(np.float32(corners)).astype(np.int32).reshape((-1, 1, 2))
    cv2.polylines(p1, [pts_i], True, (0, 255, 0), max(2, W // 480), cv2.LINE_AA)

    # Panel 3: zoomed crop tightly framing the portal + border seam
    xs = [c[0] for c in corners]
    ys = [c[1] for c in corners]
    pad_x = max(24, int((max(xs) - min(xs)) * 0.14))
    pad_y = max(24, int((max(ys) - min(ys)) * 0.14))
    cx0, cy0 = max(0, int(min(xs)) - pad_x), max(0, int(min(ys)) - pad_y)
    cx1, cy1 = min(W, int(max(xs)) + pad_x), min(H, int(max(ys)) + pad_y)
    crop = out_bgr[cy0:cy1, cx0:cx1]

    panel_w, panel_h = 640, int(round(640 * H / max(1, W)))
    p1_r = cv2.resize(p1, (panel_w, panel_h), interpolation=cv2.INTER_AREA)
    p2_r = cv2.resize(out_bgr, (panel_w, panel_h), interpolation=cv2.INTER_AREA)
    p3_r = cv2.resize(crop, (panel_w, panel_h), interpolation=cv2.INTER_AREA)
    for img, lbl in ((p1_r, "1. MASK & QUAD"), (p2_r, "2. FULL COMPOSITE"), (p3_r, "3. PORTAL SEAM CROP")):
        cv2.rectangle(img, (8, 8), (240, 34), (0, 0, 0), -1)
        cv2.putText(img, lbl, (14, 27), cv2.FONT_HERSHEY_SIMPLEX, 0.58, (0, 255, 180), 1, cv2.LINE_AA)

    strip = np.concatenate([p1_r, p2_r, p3_r], axis=1)
    preview_path.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(preview_path), strip, [int(cv2.IMWRITE_JPEG_QUALITY), 92])


def main() -> int:
    ap = argparse.ArgumentParser(description="Composite an anchor/frame into a window, mirror, or screen portal.")
    ap.add_argument("--plate", required=True, help="Exterior/template plate image (window, mirror, CRT, doorway)")
    ap.add_argument("--source", required=True, help="Source image or MP4 clip to insert inside the portal")
    ap.add_argument("--output", required=True, help="Output composited image path (.jpg or .png)")
    ap.add_argument("--source-time", type=float, default=None, help="Timestamp in seconds if --source is a video MP4")
    ap.add_argument("--corners", default=None, help="4 portal corners 'x1,y1;x2,y2;x3,y3;x4,y4' (pixels or 0..1)")
    ap.add_argument("--auto-aperture", choices=("bright", "dark"), default=None, help="Auto-detect central portal quad")
    ap.add_argument("--roi", default=None, help="Search ROI 'x0,y0,x1,y1' for --auto-aperture")
    ap.add_argument("--thresh", type=int, default=None, help="Optional fixed grayscale threshold for --auto-aperture")
    ap.add_argument("--use-contour-mask", action="store_true", help="Clip to detected contour shape inside quad")
    ap.add_argument("--curved", action="store_true", help="Use curved CRT monitor solver (work/pipeline/crt_screen.py)")
    ap.add_argument("--mask", default=None, help="Optional explicit grayscale mask PNG (white=insert, black=plate)")
    ap.add_argument("--fit", choices=("cover", "hybrid", "stretch", "contain"), default="cover")
    ap.add_argument("--zoom", type=float, default=1.0, help="Extra zoom into source (>=1.0)")
    ap.add_argument("--shift-x", type=float, default=0.0, help="Horizontal source pan (-0.5..0.5)")
    ap.add_argument("--shift-y", type=float, default=0.0, help="Vertical source pan (-0.5..0.5)")
    ap.add_argument("--inset", type=float, default=0.0, help="Shrink (>0) or expand (<0) portal mask by N pixels")
    ap.add_argument("--feather", type=float, default=3.0, help="Edge feather blur in pixels")
    ap.add_argument("--keep-dark-mullions", type=int, default=None, help="Preserve plate pixels darker than threshold")
    ap.add_argument("--mullion-erode", type=int, default=0, help="Erode preserved mullion mask by N pixels")
    ap.add_argument("--glass-reflect", type=float, default=0.18, help="Glass highlight/rain overlay strength (0..1)")
    ap.add_argument("--vignette", type=float, default=0.25, help="Recessed portal edge shadow strength (0..1)")
    ap.add_argument("--monochrome", action="store_true", help="Force pure neutral greyscale monochrome output")
    ap.add_argument("--gain", type=float, default=1.0, help="Source brightness multiplier")
    ap.add_argument("--gamma", type=float, default=1.0, help="Source gamma adjustment")
    ap.add_argument("--black-lift", type=float, default=0.0, help="Lift source blacks (-0.2..0.2)")
    ap.add_argument("--grain", type=float, default=0.015, help="Subtle 35mm film grain amplitude")
    ap.add_argument("--scanlines", type=float, default=0.0, help="Optional CRT scanlines strength (0..1)")
    ap.add_argument("--resize", default=None, help="Optional final output WxH (e.g. 1920x1088)")
    ap.add_argument("--preview", default=None, help="Optional 3-panel visual QA JPEG path")
    ap.add_argument("--backup-dir", default=None, help="Backup existing --output into this folder before overwriting")
    args = ap.parse_args()

    cv2, np = _ensure_cv2()
    plate_p, src_p, out_p = Path(args.plate), Path(args.source), Path(args.output)
    if not plate_p.is_file():
        raise SystemExit(f"Plate file not found: {plate_p}")
    if not src_p.is_file():
        raise SystemExit(f"Source file not found: {src_p}")

    tmp_frame = None
    try:
        if src_p.suffix.lower() in (".mp4", ".mov", ".mkv", ".webm"):
            fd, tmp_name = tempfile.mkstemp(suffix=".png", prefix="mvg_portal_src_")
            os.close(fd)
            tmp_frame = Path(tmp_name)
            src_img_p = _extract_video_frame(src_p, args.source_time or 0.0, tmp_frame)
        else:
            src_img_p = src_p

        if args.backup_dir:
            bk = _backup_if_needed(out_p, Path(args.backup_dir))
            if bk:
                print(f"[Backup] Saved previous file -> {bk}")

        if args.curved:
            from pipeline.crt_screen import composite_crt_screen_into_anchor

            crt_cfg: dict[str, Any] = {"fit": args.fit}
            if args.scanlines > 0:
                crt_cfg["scanlines"] = args.scanlines
            if args.corners:
                plate_tmp = cv2.imread(str(plate_p))
                c_pts = _parse_corners(args.corners, plate_tmp.shape[1], plate_tmp.shape[0])
                crt_cfg["corners"] = [list(pt) for pt in c_pts]
            ok = composite_crt_screen_into_anchor(plate_p, src_img_p, out_p, crt_cfg=crt_cfg)
            if not ok:
                raise SystemExit("Curved CRT composite failed; check plate contrast or provide --corners.")
            print(json.dumps({"ok": True, "mode": "curved_crt", "output": str(out_p)}, indent=2))
            return 0

        plate_bgr = cv2.imread(str(plate_p))
        src_bgr = cv2.imread(str(src_img_p))
        if plate_bgr is None or src_bgr is None:
            raise SystemExit("Failed to load plate or source image.")
        H, W = plate_bgr.shape[:2]

        aperture_mask = None
        if args.corners:
            corners = _parse_corners(args.corners, W, H)
        elif args.auto_aperture:
            roi = _parse_roi(args.roi, W, H) if args.roi else None
            corners, det_mask, bbox_quad = _detect_aperture_quad(plate_bgr, args.auto_aperture, roi, args.thresh, cv2, np)
            if args.use_contour_mask:
                aperture_mask = det_mask
                corners = bbox_quad
        else:
            raise SystemExit("Provide either --corners or --auto-aperture bright|dark.")

        out_bgr, alpha, meta = composite_flat_portal(
            plate_bgr,
            src_bgr,
            corners,
            aperture_mask=aperture_mask,
            explicit_mask_path=Path(args.mask) if args.mask else None,
            fit=args.fit,
            zoom=args.zoom,
            shift_x=args.shift_x,
            shift_y=args.shift_y,
            inset_px=args.inset,
            feather_px=args.feather,
            keep_dark_mullions=args.keep_dark_mullions,
            mullion_erode=args.mullion_erode,
            glass_reflect=args.glass_reflect,
            vignette=args.vignette,
            monochrome=args.monochrome,
            gain=args.gain,
            gamma=args.gamma,
            black_lift=args.black_lift,
            grain=args.grain,
            scanlines=args.scanlines,
            cv2=cv2,
            np=np,
        )

        if args.resize:
            rw, rh = (int(v) for v in args.resize.lower().split("x"))
            if (rw, rh) != (out_bgr.shape[1], out_bgr.shape[0]):
                out_bgr = cv2.resize(out_bgr, (rw, rh), interpolation=cv2.INTER_LANCZOS4)
                meta["resized_to"] = [rw, rh]

        out_p.parent.mkdir(parents=True, exist_ok=True)
        if out_p.suffix.lower() in (".jpg", ".jpeg"):
            cv2.imwrite(str(out_p), out_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), 95])
        else:
            cv2.imwrite(str(out_p), out_bgr)

        if args.preview:
            _write_qa_preview(plate_bgr, out_bgr, corners, alpha, Path(args.preview), cv2, np)
            meta["preview"] = str(args.preview)

        meta["ok"] = True
        meta["output"] = str(out_p)
        print(json.dumps(meta, indent=2))
        return 0
    finally:
        if tmp_frame is not None:
            tmp_frame.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
