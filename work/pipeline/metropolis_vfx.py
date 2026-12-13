"""Modernized 1927 Metropolis Photographic Volumetric Plasma, Tesla Arcs & Heart-Core VFX (v3).

Analytical 2D volumetric plasma-field renderer wired into Studio's `filters.metropolis_plasma`
pipeline. Uses continuous signed-ellipse distance fields, multi-octave drifting turbulence,
realistic optical light-wrap, 35mm silver-halide grain matching, and majestic 1927 Metropolis
harmonic ring speeds—completely avoiding thin wireframe strokes or rectangular matte edges.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

try:
    import cv2
    import numpy as np
except ImportError:  # Pure-stdlib safe for UI server / offline unit tests
    cv2 = None  # type: ignore[assignment]
    np = None  # type: ignore[assignment]


def metropolis_plasma_hash_payload(filters_cfg: dict | None) -> dict | None:
    """Returns compact deterministic hash payload when `filters.metropolis_plasma` is enabled."""
    if not isinstance(filters_cfg, dict):
        return None
    raw = filters_cfg.get("metropolis_plasma")
    if not isinstance(raw, dict) or not raw.get("enabled", True):
        return None
    clean = {k: v for k, v in sorted(raw.items()) if k not in ("preview_only", "notes")}
    clean.setdefault("vfx_version", 3)
    return clean


def _smoothstep(edge0: float, edge1: float, x: float) -> float:
    if edge1 <= edge0:
        return 1.0 if x >= edge1 else 0.0
    t = max(0.0, min(1.0, (x - edge0) / (edge1 - edge0)))
    return t * t * (3.0 - 2.0 * t)


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def _make_plasma_noise_tile(size: int = 256, seed: int = 1927) -> np.ndarray:
    """Precomputes a seamless multi-octave turbulent plasma texture [0..1] for organic optical glow."""
    rng = np.random.default_rng(seed)
    acc = np.zeros((size, size), dtype=np.float32)
    weight_sum = 0.0
    for grid, w in ((6, 0.45), (14, 0.32), (30, 0.16), (64, 0.07)):
        base = rng.random((grid, grid), dtype=np.float32)
        # Pad 1 pixel periodically so resize wraps seamlessly
        tiled = np.pad(base, ((0, 1), (0, 1)), mode="wrap")
        up = cv2.resize(tiled, (size + 1, size + 1), interpolation=cv2.INTER_CUBIC)[:size, :size]
        acc += up * w
        weight_sum += w
    acc /= max(1e-6, weight_sum)
    acc = (acc - acc.min()) / max(1e-5, acc.max() - acc.min())
    return acc


_NOISE_CACHE: dict[int, np.ndarray] = {}


def _get_noise_tile(seed: int = 1927) -> np.ndarray:
    if seed not in _NOISE_CACHE:
        _NOISE_CACHE[seed] = _make_plasma_noise_tile(256, seed=seed)
    return _NOISE_CACHE[seed]


def _extract_robot_silhouette(
    frame_bgr: np.ndarray,
    cx: float,
    y_top: float,
    y_bot: float,
    half_w: float,
    prev_matte: np.ndarray | None = None,
) -> np.ndarray:
    """Computes a smooth, strictly organic robot body matte (ZERO rectangular clipping box!)."""
    h, w = frame_bgr.shape[:2]
    sh, sw = h // 2, w // 2
    gray = cv2.cvtColor(cv2.resize(frame_bgr, (sw, sh), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)

    # Smooth elliptical soft envelope strictly around the robot body (never reaches overhead sphere!)
    ys = np.arange(sh, dtype=np.float32)[:, None]
    xs = np.arange(sw, dtype=np.float32)[None, :]
    scx, sy0, sy1, shw = cx * 0.5, y_top * 0.5, y_bot * 0.5, half_w * 0.5
    scy = 0.5 * (sy0 + sy1)
    sry = max(8.0, 0.52 * (sy1 - sy0))
    srx = max(8.0, shw * 1.12)
    ell_d = np.sqrt(((xs - scx) / srx) ** 2 + ((ys - scy) / sry) ** 2)
    soft_env = np.clip((1.18 - ell_d) / 0.35, 0.0, 1.0)
    # Smooth vertical cut strictly below overhead sphere (y_top) and above Maria's tube (y_bot)
    top_gate = np.clip((ys - (sy0 - 0.008 * sh)) / max(4.0, 0.025 * sh), 0.0, 1.0)
    bot_gate = np.clip(((sy1 + 0.015 * sh) - ys) / max(4.0, 0.030 * sh), 0.0, 1.0)
    gate = soft_env * top_gate * bot_gate

    # Threshold gleaming brushed-metal silhouette only inside the soft organic body envelope
    masked_luma = (gray.astype(np.float32) * gate).astype(np.uint8)
    _, bw = cv2.threshold(masked_luma, 34, 255, cv2.THRESH_BINARY)
    k = max(5, int(shw * 0.24) | 1)
    closed = cv2.morphologyEx(bw, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))
    closed = cv2.morphologyEx(closed, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))

    # Keep only the primary central robot component (never stray background highlights)
    num_lbl, labels, stats, centroids = cv2.connectedComponentsWithStats(closed)
    keep = np.zeros_like(closed)
    for lid in range(1, num_lbl):
        if stats[lid, cv2.CC_STAT_AREA] < max(60, int(shw * 2)):
            continue
        if abs(centroids[lid][0] - scx) < shw * 0.72:
            keep[labels == lid] = 255

    soft = cv2.GaussianBlur(keep, (9, 9), 0).astype(np.float32) / 255.0
    # Multiply by organic envelope so edge can NEVER form a sharp rectangular border
    soft *= gate
    if prev_matte is not None and prev_matte.shape == soft.shape:
        soft = 0.60 * soft + 0.40 * prev_matte
    return soft


def _add_radial_glow(
    buf: np.ndarray,
    cx: float,
    cy: float,
    radius: float,
    bgr: tuple[float, float, float],
    power: float = 1.5,
) -> None:
    """Adds smooth radial exponential glow directly into a half-res float32 BGR buffer."""
    h, w = buf.shape[:2]
    r = max(3.0, float(radius))
    x0, x1 = max(0, int(cx - r * 3.0)), min(w, int(cx + r * 3.0) + 1)
    y0, y1 = max(0, int(cy - r * 3.0)), min(h, int(cy + r * 3.0) + 1)
    if x1 <= x0 or y1 <= y0:
        return
    xs = (np.arange(x0, x1, dtype=np.float32) - cx)[None, :]
    ys = (np.arange(y0, y1, dtype=np.float32) - cy)[:, None]
    d = np.sqrt(xs * xs + ys * ys) / r
    g = np.exp(-(d ** power))[:, :, None]
    buf[y0:y1, x0:x1] += g * np.array(bgr, dtype=np.float32)[None, None, :]


def _add_tapered_flare(
    buf: np.ndarray,
    cx: float,
    cy: float,
    length: float,
    width: float,
    angle_deg: float,
    bgr: tuple[float, float, float],
) -> None:
    """Adds smooth optical diffraction spike tapering cleanly to zero."""
    h, w = buf.shape[:2]
    rad = math.radians(angle_deg)
    ca, sa = math.cos(rad), math.sin(rad)
    rb = int(length * 1.5) + 4
    x0, x1 = max(0, int(cx - rb)), min(w, int(cx + rb) + 1)
    y0, y1 = max(0, int(cy - rb)), min(h, int(cy + rb) + 1)
    if x1 <= x0 or y1 <= y0:
        return
    dx = (np.arange(x0, x1, dtype=np.float32) - cx)[None, :]
    dy = (np.arange(y0, y1, dtype=np.float32) - cy)[:, None]
    along = dx * ca + dy * sa
    perp = -dx * sa + dy * ca
    g = np.exp(-np.abs(along) / max(3.0, length * 0.40)) * np.exp(-0.5 * (perp / max(1.2, width)) ** 2)
    buf[y0:y1, x0:x1] += g[:, :, None] * np.array(bgr, dtype=np.float32)[None, None, :]


def _add_volumetric_plasma_ring(
    back_buf: np.ndarray,
    front_buf: np.ndarray,
    cx: float,
    cy: float,
    rx: float,
    ry: float,
    phase: float,
    intensity: float,
    noise_tile: np.ndarray,
    band_thickness: float = 1.0,
) -> None:
    """Renders a THICK, PHOTOGRAPHIC, VOLUMETRIC 3-band Metropolis concentric plasma ring
    using a continuous analytical signed-ellipse field + drifting 2D turbulence (ZERO wireframe lines!).
    """
    if intensity <= 0.01 or rx < 8 or ry < 2.5:
        return
    h, w = back_buf.shape[:2]
    s = max(0.55, band_thickness)
    mist_sig = 9.5 * s
    # Guarantee exact zero (< 1e-6) well inside the ROI box so ZERO rectangular seam can ever appear!
    pad_margin = int(max(44.0 * s, mist_sig * 4.5)) + 8
    pad_x = int(rx + pad_margin)
    pad_y = int(ry + pad_margin)
    x0, x1 = max(0, int(cx - pad_x)), min(w, int(cx + pad_x) + 1)
    y0, y1 = max(0, int(cy - pad_y)), min(h, int(cy + pad_y) + 1)
    if x1 <= x0 or y1 <= y0:
        return

    xs = (np.arange(x0, x1, dtype=np.float32) - cx)[None, :]
    ys = (np.arange(y0, y1, dtype=np.float32) - cy)[:, None]
    nx = xs / rx
    ny = ys / ry
    r_ell = np.sqrt(nx * nx + ny * ny + 1e-6)
    grad_mag = np.sqrt((nx / rx) ** 2 + (ny / ry) ** 2 + 1e-9)
    dist_px = (r_ell - 1.0) / np.maximum(1e-4, grad_mag)

    # Sample seamless turbulent plasma noise scrolling tangentially around the ellipse
    nt_h, nt_w = noise_tile.shape
    ang = np.arctan2(ny, nx)
    u_tex = (((ang / (2.0 * math.pi)) + 0.5) * 2.0 + phase * 0.14) % 1.0
    v_tex = ((dist_px * 0.020) + phase * 0.08) % 1.0
    ui = (u_tex * (nt_w - 1)).astype(np.int32)
    vi = (v_tex * (nt_h - 1)).astype(np.int32)
    turb = noise_tile[vi, ui]

    d_mod = dist_px + (turb - 0.5) * (2.2 * s)

    # Authentic Metropolis 3-band concentric luminous ribbons: thick, soft-edged, clearly separated, never blowing out the robot!
    b_outer = 0.58 * np.exp(-0.5 * ((d_mod - 9.5 * s) / (2.1 * s)) ** 2)
    b_main = 0.95 * np.exp(-0.5 * ((d_mod - 0.0) / (2.8 * s)) ** 2)
    b_inner = 0.64 * np.exp(-0.5 * ((d_mod + 9.0 * s) / (2.0 * s)) ** 2)
    b_hot = 0.65 * np.exp(-0.5 * ((d_mod - 0.0) / (1.0 * s)) ** 2) + 0.28 * np.exp(-0.5 * ((d_mod - 9.5 * s) / (0.9 * s)) ** 2)
    b_mist = 0.22 * np.exp(-0.5 * (d_mod / mist_sig) ** 2) * (0.65 + 0.70 * turb)

    # Smooth hard-zero window near ROI border for absolute zero-seam guarantee
    ex = np.clip((pad_x - np.abs(xs)) / max(8.0, pad_margin * 0.35), 0.0, 1.0)
    ey = np.clip((pad_y - np.abs(ys)) / max(8.0, pad_margin * 0.35), 0.0, 1.0)
    edge_win = ex * ey

    cos_a = np.abs(nx / r_ell)
    limb = 0.76 + 0.38 * (cos_a * cos_a)
    shimmer = 0.78 + 0.44 * turb

    ribbon = (b_main + b_outer + b_inner) * shimmer * limb * edge_win
    core = b_hot * (0.86 + 0.28 * turb) * limb * edge_win
    mist = b_mist * limb * edge_win

    # Rich modernized theatrical Metropolis palette (BGR):
    # Crisp white-hot inner filament -> luminous warm golden-champagne plasma ribbons -> delicate electric cyan-violet fringe!
    r_ch = (core * 215.0 + ribbon * 175.0 + mist * 115.0) * intensity
    g_ch = (core * 205.0 + ribbon * 148.0 + mist * 95.0) * intensity
    b_ch = (core * 185.0 + ribbon * 90.0 + mist * 85.0) * intensity
    outer_rim = np.exp(-0.5 * ((d_mod - 14.0 * s) / (4.2 * s)) ** 2) * turb * limb * edge_win * intensity
    b_ch += outer_rim * 95.0
    g_ch += outer_rim * 58.0
    r_ch += outer_rim * 42.0

    # Smooth continuous front vs back split (ZERO seam at left/right sides of ellipse!)
    front_w = np.clip((ny + 0.22) / 0.44, 0.0, 1.0)
    front_w = front_w * front_w * (3.0 - 2.0 * front_w)
    back_w = (1.0 - front_w) * 0.85

    ring_bgr = np.stack([b_ch, g_ch, r_ch], axis=2)
    front_buf[y0:y1, x0:x1] += ring_bgr * front_w[:, :, None]
    back_buf[y0:y1, x0:x1] += ring_bgr * back_w[:, :, None]


def _fractal_bolt_points(
    p0: tuple[float, float],
    p1: tuple[float, float],
    rng: np.random.Generator,
    jitter: float = 0.16,
    depth: int = 6,
) -> np.ndarray:
    pts = [np.array(p0, dtype=np.float32), np.array(p1, dtype=np.float32)]
    for d in range(depth):
        new_pts = [pts[0]]
        scale = jitter * (0.55 ** d)
        for i in range(len(pts) - 1):
            a, b = pts[i], pts[i + 1]
            mid = 0.5 * (a + b)
            seg = b - a
            perp = np.array([-seg[1], seg[0]], dtype=np.float32)
            new_pts.append(mid + perp * float(rng.normal(0.0, scale)))
            new_pts.append(b)
        pts = new_pts
    return np.array(pts, dtype=np.int32).reshape(-1, 1, 2)


def _draw_photographic_tesla_canopy(
    canopy_buf: np.ndarray,
    bolt_buf: np.ndarray,
    sw: int,
    sh: int,
    sphere_xy: tuple[float, float],
    tube_l: tuple[float, float],
    tube_r: tuple[float, float],
    tube_m: tuple[float, float],
    strength: float,
    frame_idx: int,
    t_sec: float,
    noise_tile: np.ndarray,
    seed: int = 1927,
) -> float:
    """Renders luminous silver-white/champagne Metropolis conical Tesla discharge & braided fractal arcs."""
    if strength <= 0.01:
        return 0.0

    sx, sy = sphere_xy
    pulse = 0.86 + 0.14 * math.sin(t_sec * 13.0) + 0.06 * math.sin(t_sec * 27.3)
    sp_int = min(1.2, strength * pulse)

    # 1. Blazing incandescent silver-gold radial corona around overhead sphere
    _add_radial_glow(canopy_buf, sx, sy, sw * 0.115, (145 * sp_int, 165 * sp_int, 190 * sp_int), power=1.45)
    _add_radial_glow(canopy_buf, sx, sy, sw * 0.052, (215 * sp_int, 228 * sp_int, 240 * sp_int), power=1.80)

    # 2. Silky luminous silver-white + pale champagne volumetric Metropolis conical plasma veil
    nt_h, nt_w = noise_tile.shape
    for target_xy, wt_top, wt_bot, wt in (
        (tube_l, sw * 0.028, sw * 0.072, 0.36),
        (tube_r, sw * 0.028, sw * 0.072, 0.36),
        (tube_m, sw * 0.024, sw * 0.044, 0.24),
    ):
        x0, y0 = sx, sy
        x1, y1 = target_xy
        vx, vy = x1 - x0, y1 - y0
        slen = max(1.0, math.hypot(vx, vy))
        ux, uy = vx / slen, vy / slen
        px, py = -uy, ux
        pad = int(max(wt_top, wt_bot) * 1.8) + 8
        bx0, bx1 = max(0, int(min(x0, x1) - pad)), min(sw, int(max(x0, x1) + pad) + 1)
        by0, by1 = max(0, int(min(y0, y1) - pad)), min(sh, int(max(y0, y1) + pad) + 1)
        if bx1 <= bx0 or by1 <= by0:
            continue
        gx = (np.arange(bx0, bx1, dtype=np.float32) - x0)[None, :]
        gy = (np.arange(by0, by1, dtype=np.float32) - y0)[:, None]
        along = (gx * ux + gy * uy) / slen
        perp = gx * px + gy * py
        in_seg = np.clip(1.0 - np.maximum(0.0, -along) * 10.0, 0.0, 1.0) * np.clip(1.0 - np.maximum(0.0, along - 1.0) * 8.0, 0.0, 1.0)
        ac = np.clip(along, 0.0, 1.0)
        cur_w = wt_top * (1.0 - ac) + wt_bot * ac
        # Sample animated plasma turbulence scrolling downward from sphere to cylinder
        ui = (((perp / np.maximum(4.0, cur_w * 2.5)) + 0.5) * (nt_w - 1)).astype(np.int32) % nt_w
        vi = (((ac * 1.6 - t_sec * 0.65) % 1.0) * (nt_h - 1)).astype(np.int32) % nt_h
        turb = noise_tile[vi, ui]
        # Filamentary volumetric veil (brighter near sphere & tube, ionized silver-champagne with electric-blue tint)
        beam = in_seg * np.exp(-0.5 * (perp / np.maximum(2.0, cur_w)) ** 2) * (0.45 + 0.95 * turb * turb) * strength * wt * pulse
        canopy_buf[by0:by1, bx0:bx1] += beam[:, :, None] * np.array([175.0, 182.0, 198.0], dtype=np.float32)[None, None, :]

    # 3. Braided high-voltage 1-2 frame staccato Tesla lightning discharges (photographic white-blue-gold!)
    rng = np.random.default_rng(seed + frame_idx * 1013)
    strobe = 0.12 * strength * pulse
    if rng.random() < 0.56 * min(1.0, strength * 1.15):
        n_bolts = 2 if strength > 0.55 else 1
        targets = [tube_l, tube_r, tube_m]
        chosen = rng.choice(len(targets), size=min(len(targets), n_bolts), replace=False)
        strobe = min(1.0, strobe + 0.50 * strength)
        for idx_t in chosen:
            tx, ty = targets[int(idx_t)]
            tx += float(rng.normal(0.0, sw * 0.022))
            bolt_int = min(1.25, strength * float(rng.uniform(0.85, 1.25)))
            # Draw 2 intertwined plasma strands per discharge (looks like real photographed Jacob's-ladder arc!)
            for strand_i, jit_v in ((0, 0.15), (1, 0.21)):
                pts = _fractal_bolt_points(sphere_xy, (tx, ty), rng, jitter=jit_v, depth=6)
                s_mul = bolt_int * (1.0 if strand_i == 0 else 0.55)
                cv2.polylines(canopy_buf, [pts], False, (220 * s_mul, 175 * s_mul, 165 * s_mul), max(3, int(sw * 0.009)), cv2.LINE_AA)
                cv2.polylines(bolt_buf, [pts], False, (255 * s_mul, 248 * s_mul, 242 * s_mul), max(1, int(sw * 0.0022)), cv2.LINE_AA)
                if strand_i == 0:
                    for _ in range(2):
                        bi = int(rng.integers(len(pts) // 5, max(len(pts) // 5 + 1, (4 * len(pts)) // 5)))
                        bp = (float(pts[bi, 0, 0]), float(pts[bi, 0, 1]))
                        ep = (bp[0] + float(rng.normal(0.0, sw * 0.085)), bp[1] + float(rng.uniform(sh * 0.04, sh * 0.14)))
                        bpts = _fractal_bolt_points(bp, ep, rng, jitter=0.24, depth=4)
                        cv2.polylines(canopy_buf, [bpts], False, (205 * s_mul * 0.6, 155 * s_mul * 0.6, 170 * s_mul * 0.6), max(2, int(sw * 0.004)), cv2.LINE_AA)
                        cv2.polylines(bolt_buf, [bpts], False, (240 * s_mul * 0.75, 232 * s_mul * 0.75, 245 * s_mul * 0.75), 1, cv2.LINE_AA)
            # Soft terminal corona flare where arc hits metal glass-tube cap
            _add_radial_glow(canopy_buf, tx, ty, sw * 0.038, (185 * bolt_int, 205 * bolt_int, 225 * bolt_int), power=1.55)
            _add_radial_glow(bolt_buf, tx, ty, sw * 0.012, (245 * bolt_int, 250 * bolt_int, 255 * bolt_int), power=1.85)

    return strobe


def _draw_heart_and_veins(
    front_buf: np.ndarray,
    matte_half: np.ndarray,
    cx: float,
    y_heart: float,
    body_w: float,
    body_h: float,
    heart_pulse: float,
    vein_strength: float,
    t_sec: float,
) -> None:
    """Renders soft optical starburst Metropolis heart core & delicate interior-masked glowing veins."""
    if heart_pulse <= 0.02 and vein_strength <= 0.02:
        return

    sh, sw = front_buf.shape[:2]
    if heart_pulse > 0.02:
        hp = min(1.05, heart_pulse)
        _add_radial_glow(front_buf, cx, y_heart, body_w * 0.065, (205 * hp, 235 * hp, 255 * hp), power=1.85)
        _add_radial_glow(front_buf, cx, y_heart, body_w * 0.24, (115 * hp, 175 * hp, 225 * hp), power=1.40)
        _add_tapered_flare(front_buf, cx, y_heart, body_w * (0.40 + 0.20 * hp), max(2.2, body_w * 0.018), 48.0, (145 * hp, 200 * hp, 240 * hp))
        _add_tapered_flare(front_buf, cx, y_heart, body_w * (0.40 + 0.20 * hp), max(2.2, body_w * 0.018), 132.0, (145 * hp, 200 * hp, 240 * hp))
        _add_tapered_flare(front_buf, cx, y_heart, body_w * (0.78 + 0.35 * hp), max(1.8, body_w * 0.011), 0.0, (160 * hp, 205 * hp, 240 * hp))

    if vein_strength > 0.02:
        vp = vein_strength * (0.78 + 0.22 * math.sin(t_sec * 8.0))
        vbuf = np.zeros((sh, sw, 3), dtype=np.float32)
        rng_v = np.random.default_rng(19277)
        branches = [
            [(0.0, 0.0), (-0.11, -0.08), (-0.23, -0.10), (-0.31, -0.01), (-0.34, 0.16)],
            [(0.0, 0.0), (0.11, -0.08), (0.23, -0.10), (0.31, -0.01), (0.34, 0.16)],
            [(0.0, 0.0), (-0.04, -0.12), (-0.05, -0.20)],
            [(0.0, 0.0), (0.04, -0.12), (0.05, -0.20)],
            [(0.0, 0.0), (-0.13, 0.08), (-0.17, 0.22), (-0.12, 0.36)],
            [(0.0, 0.0), (0.13, 0.08), (0.17, 0.22), (0.12, 0.36)],
            [(0.0, 0.0), (0.0, 0.15), (0.0, 0.36)],
        ]
        for b in branches:
            dense = []
            for i in range(len(b) - 1):
                p0 = (cx + b[i][0] * body_w, y_heart + b[i][1] * body_h)
                p1 = (cx + b[i + 1][0] * body_w, y_heart + b[i + 1][1] * body_h)
                seg = _fractal_bolt_points(p0, p1, rng_v, jitter=0.08, depth=3)
                dense.append(seg if i == 0 else seg[1:])
            full_pts = np.vstack(dense)
            cv2.polylines(vbuf, [full_pts], False, (105 * vp, 180 * vp, 235 * vp), max(2, int(body_w * 0.016)), cv2.LINE_AA)
            cv2.polylines(vbuf, [full_pts], False, (215 * vp, 240 * vp, 255 * vp), 1, cv2.LINE_AA)
        vbuf = cv2.GaussianBlur(vbuf, (0, 0), sigmaX=1.8)
        inner = cv2.erode((matte_half * 255.0).astype(np.uint8), np.ones((5, 5), np.uint8))
        inner_f = cv2.GaussianBlur(inner, (7, 7), 0).astype(np.float32)[:, :, None] / 255.0
        front_buf += vbuf * inner_f


def _compute_harmonic_rings(
    t_abs: float,
    onset_t: float,
    surge_t: float,
    speed_mul: float = 1.0,
) -> tuple[list[tuple[float, float]], float]:
    """Majestic 1927 Metropolis counter-oscillating harmonic ring positions & heart-crossing flare."""
    if t_abs < onset_t:
        return [], 0.0

    ramp_onset = _smoothstep(onset_t, onset_t + 1.2, t_abs)
    ramp_surge = _smoothstep(surge_t, surge_t + 2.8, t_abs)
    dt = max(0.0, t_abs - onset_t)

    # Authentic weighty Metropolis tempo: ~6.0s onset accordion -> ~3.8s peak wave train!
    omega = (0.54 + 0.36 * ramp_surge) * speed_mul
    phase = dt * omega

    rings: list[tuple[float, float]] = []
    collision_flare = 0.0
    u_heart = 0.44

    # Primary opposing pair (symmetrical 1:24:20-1:24:25 convergence & crossing!)
    rings.append((0.48 - 0.44 * math.cos(phase), ramp_onset))
    rings.append((0.48 + 0.44 * math.cos(phase), ramp_onset))

    # Multi-ring harmonic wave trains fading in smoothly for surge (4 -> 6 lush thick ribbons!)
    if ramp_surge > 0.01:
        for k, shift in ((1, 2.0 * math.pi / 3.0), (2, 4.0 * math.pi / 3.0)):
            w_k = _smoothstep(0.0 if k == 1 else 0.40, 0.72 if k == 1 else 1.0, ramp_surge)
            if w_k <= 0.01:
                continue
            p_k = phase + shift
            rings.append((0.48 - 0.44 * math.cos(p_k), w_k * 0.90))
            rings.append((0.48 + 0.44 * math.cos(p_k), w_k * 0.90))

    for u_val, inten in rings:
        dist = abs(u_val - u_heart)
        if dist < 0.09:
            collision_flare = max(collision_flare, inten * (1.0 - dist / 0.09) ** 1.7)

    return rings, min(1.0, collision_flare)


def render_metropolis_vfx_frame(
    frame_bgr: np.ndarray,
    t_local: float,
    frame_idx: int,
    cfg: dict[str, Any],
    prev_matte: np.ndarray | None = None,
) -> tuple[np.ndarray, np.ndarray]:
    """Renders photographic volumetric Metropolis plasma rings, Tesla arcs, light-wrap & 35mm grain."""
    h, w = frame_bgr.shape[:2]
    sh, sw = h // 2, w // 2
    mode = str(cfg.get("mode", "wide")).strip().lower()
    phase_offset = float(cfg.get("phase_offset_s", 0.0))
    t_abs = t_local + phase_offset

    onset_t = float(cfg.get("onset_s", 2.0))
    surge_t = float(cfg.get("surge_s", 5.0))
    fade_in_start = float(cfg.get("fade_in_start_s", 0.0))
    fade_in_end = float(cfg.get("fade_in_end_s", 0.0))
    fade_out_start = float(cfg.get("fade_out_start_s", 999.0))
    fade_out_end = float(cfg.get("fade_out_end_s", 999.0))
    speed_mul = float(cfg.get("ring_speed", 1.0))
    intensity_mul = float(cfg.get("intensity", 1.0))

    env_in = _smoothstep(fade_in_start, fade_in_end, t_local) if fade_in_end > fade_in_start else 1.0
    env_out = 1.0 - _smoothstep(fade_out_start, fade_out_end, t_local) if fade_out_end > fade_out_start else 1.0
    master_env = env_in * env_out * intensity_mul
    if master_env <= 0.005:
        return frame_bgr, (prev_matte if prev_matte is not None else np.zeros((sh, sw), dtype=np.float32))

    if mode == "push_morph":
        zoom_u = _smoothstep(float(cfg.get("zoom_start_s", 0.0)), float(cfg.get("zoom_end_s", 5.4)), t_local)
    elif mode == "medium":
        zoom_u = 1.0
    else:
        zoom_u = 0.0

    # Coordinates in half-resolution working space (fast, silky optical bloom!)
    cx_f = _lerp(0.536 * w, 0.500 * w, zoom_u)
    y_top_f = _lerp(0.212 * h, 0.095 * h, zoom_u)
    y_bot_f = _lerp(0.675 * h, 0.955 * h, zoom_u)
    shoulder_w_f = _lerp(0.145 * w, 0.255 * w, zoom_u)

    cx, y_top, y_bot = cx_f * 0.5, y_top_f * 0.5, y_bot_f * 0.5
    body_h = y_bot - y_top
    shoulder_w = shoulder_w_f * 0.5

    # Authentic Metropolis proportions: lush thick bands, wide breathing mid-body expansion!
    rx_base = shoulder_w * _lerp(0.84, 1.18, zoom_u)
    breathe_amp = _lerp(0.22, 0.44, zoom_u)
    tilt_ratio = _lerp(0.165, 0.155, zoom_u)
    band_thick = _lerp(0.68, 1.22, zoom_u)

    matte_half = _extract_robot_silhouette(frame_bgr, cx_f, y_top_f, y_bot_f, shoulder_w_f * 0.62, prev_matte=prev_matte)
    noise_tile = _get_noise_tile(int(cfg.get("seed", 1927)))
    rings, collision_flare = _compute_harmonic_rings(t_abs, onset_t, surge_t, speed_mul=speed_mul)

    canopy_buf = np.zeros((sh, sw, 3), dtype=np.float32)
    bolt_buf = np.zeros((sh, sw, 3), dtype=np.float32)
    ring_back = np.zeros((sh, sw, 3), dtype=np.float32)
    ring_front = np.zeros((sh, sw, 3), dtype=np.float32)

    # 1. Photographic conical Tesla discharge & braided fractal lightning (wide mode only)
    canopy_env = (1.0 - _smoothstep(0.15, 0.60, zoom_u)) * _smoothstep(onset_t - 0.6, onset_t + 1.8, t_abs) * master_env
    strobe = 0.0
    if canopy_env > 0.01:
        sphere_xy = (0.468 * sw, _lerp(0.128 * sh, -0.15 * sh, zoom_u))
        strobe = _draw_photographic_tesla_canopy(
            canopy_buf, bolt_buf, sw, sh,
            sphere_xy, (0.175 * sw, 0.725 * sh), (0.825 * sw, 0.725 * sh), (0.520 * sw, 0.725 * sh),
            strength=canopy_env, frame_idx=frame_idx, t_sec=t_abs,
            noise_tile=noise_tile, seed=int(cfg.get("seed", 1927)),
        )

    # 2. Thick photographic volumetric Metropolis breathing plasma rings
    relight_band = np.zeros((sh, 1), dtype=np.float32)
    yy_s = np.arange(sh, dtype=np.float32)[:, None]

    for idx_r, (u_pos, r_int) in enumerate(rings):
        eff_int = r_int * master_env
        if eff_int <= 0.01:
            continue
        cy = y_top + u_pos * body_h
        breathe = math.sin(math.pi * max(0.0, min(1.0, u_pos))) ** 1.25
        rx = rx_base * (1.0 + breathe_amp * breathe)
        ry = rx * tilt_ratio
        lum_boost = eff_int * (0.76 + 0.28 * breathe)
        r_phase = t_abs * (1.2 + 0.25 * idx_r) + idx_r * 1.7

        _add_volumetric_plasma_ring(ring_back, ring_front, cx, cy, rx, ry, r_phase, lum_boost, noise_tile, band_thickness=band_thick)
        band_sigma = max(8.0, body_h * 0.095)
        relight_band += lum_boost * np.exp(-0.5 * ((yy_s - cy) / band_sigma) ** 2)

    # 3. Collision-triggered starburst heart core & interior-masked glowing veins (S19 climax!)
    heart_start = float(cfg.get("heart_start_s", 4.2))
    veins_start = float(cfg.get("veins_start_s", 6.0))
    veins_end = float(cfg.get("veins_end_s", 11.4))
    if zoom_u > 0.35 and t_local >= heart_start:
        h_env = _smoothstep(heart_start, heart_start + 1.4, t_local) * (1.0 - _smoothstep(veins_end - 0.7, veins_end + 0.5, t_local)) * master_env
        heart_pulse = h_env * (0.24 + 0.72 * collision_flare)
        vein_str = _smoothstep(veins_start, veins_start + 1.8, t_local) * (1.0 - _smoothstep(veins_end - 0.5, veins_end + 0.4, t_local)) * master_env * 0.78
        _draw_heart_and_veins(
            ring_front, matte_half, cx, y_top + 0.44 * body_h,
            shoulder_w * 1.05, body_h * 0.82, heart_pulse, vein_str, t_abs,
        )

    # 4. Multi-scale cinematic optical lens bloom (controlled gain so robot stays razor-sharp & never washed out!)
    def _optical_bloom(buf: np.ndarray, tight_sig: float, wide_sig: float) -> np.ndarray:
        t_b = cv2.GaussianBlur(buf, (0, 0), sigmaX=tight_sig)
        w_b = cv2.GaussianBlur(buf, (0, 0), sigmaX=wide_sig)
        return buf * 0.52 + t_b * 0.30 + w_b * 0.16

    canopy_lit = _optical_bloom(canopy_buf, max(3.5, sw * 0.006), max(12.0, sw * 0.024))
    bolts_lit = bolt_buf * 0.85 + cv2.GaussianBlur(bolt_buf, (0, 0), sigmaX=1.5) * 0.50
    rback_lit = _optical_bloom(ring_back, max(2.0, sw * 0.0028), max(7.5, sw * 0.012))
    rfront_lit = _optical_bloom(ring_front, max(2.0, sw * 0.0028), max(7.5, sw * 0.012))

    # Soft screen-compress summed multi-ring overlap so 4-6 stacked rings stay luminous without whiteout!
    rfront_lit = 255.0 * (1.0 - np.exp(-np.clip(rfront_lit, 0.0, 900.0) / 210.0))
    rback_lit = 255.0 * (1.0 - np.exp(-np.clip(rback_lit, 0.0, 900.0) / 210.0))

    # 5. Physically plausible depth occlusion WITH real optical light-wrap (ZERO rectangular hole!)
    # - Back ring arcs are occluded 86% behind robot body
    # - Canopy & bolts sit behind robot with gentle 45% optical light-wrap bleeding naturally over steel edges!
    occ_ring = (1.0 - 0.86 * matte_half)[:, :, None]
    occ_canopy = (1.0 - 0.48 * matte_half)[:, :, None]
    # Soft rim light-wrap halo derived from wide canopy + back rings bleeding onto robot edges
    edge_wrap = cv2.GaussianBlur(matte_half, (0, 0), sigmaX=max(4.0, sw * 0.008)) * (1.0 - matte_half * 0.7)
    wrap_add = (canopy_lit + rback_lit) * (edge_wrap[:, :, None] * 0.35)

    vfx_half = canopy_lit * occ_canopy + bolts_lit * occ_canopy + rback_lit * occ_ring + rfront_lit + wrap_add

    # Live dynamic specular metallic relighting on the S13 robot's brushed steel armor
    gray_half = cv2.cvtColor(cv2.resize(frame_bgr, (sw, sh), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY).astype(np.float32) / 255.0
    spec_mask = np.clip((gray_half - 0.12) * 1.55, 0.0, 1.0) * matte_half
    relight_amt = np.clip(relight_band * 0.42 + strobe * 0.18, 0.0, 0.78) * spec_mask
    vfx_half += np.stack([relight_amt * 95.0, relight_amt * 145.0, relight_amt * 185.0], axis=2)

    # Smooth 140px feathered pure-B&W monochrome protection over Maria's horizontal glass cylinder (NO hard line!)
    if zoom_u < 0.45:
        mp = 1.0 - _smoothstep(0.15, 0.45, zoom_u)
        if mp > 0.01:
            y_grad = np.clip((yy_s - 0.64 * sh) / max(1.0, 0.13 * sh), 0.0, 1.0)
            y_grad = (y_grad * y_grad * (3.0 - 2.0 * y_grad)) * mp
            v_gray = (0.114 * vfx_half[:, :, 0] + 0.587 * vfx_half[:, :, 1] + 0.299 * vfx_half[:, :, 2]) * 0.58
            v_mono = np.stack([v_gray, v_gray, v_gray], axis=2)
            vfx_half = vfx_half * (1.0 - y_grad[:, :, None]) + v_mono * y_grad[:, :, None]

    # Upscale silky volumetric VFX to full frame + inject authentic fine 35mm film grain into bright plasma!
    vfx_full = cv2.resize(vfx_half, (w, h), interpolation=cv2.INTER_LINEAR)
    g_rng = np.random.default_rng(int(cfg.get("seed", 1927)) + frame_idx * 97)
    grain = g_rng.normal(1.0, 0.065, (h // 2, w // 2)).astype(np.float32)
    grain_full = cv2.resize(grain, (w, h), interpolation=cv2.INTER_LINEAR)[:, :, None]
    vfx_full *= grain_full

    # Filmic screen/additive hybrid roll-off (authentic photochemical silver-nitrate highlight compression!)
    norm_base = np.clip(frame_bgr.astype(np.float32) / 255.0, 0.0, 1.0)
    norm_vfx = np.clip(vfx_full / 255.0, 0.0, 2.4)
    # Soft screen-weighted addition so glowing plasma integrates naturally into bright metal without neon clipping
    out_lin = norm_base + norm_vfx * (1.0 - 0.36 * norm_base)
    out_filmic = np.where(out_lin > 0.80, 0.80 + 0.20 * np.tanh((out_lin - 0.80) * 1.45), out_lin)
    return np.clip(out_filmic * 255.0, 0, 255).astype(np.uint8), matte_half


def apply_metropolis_plasma_video(
    ffmpeg: Path,
    out_mp4: Path,
    plasma_cfg: dict[str, Any],
    fps: float = 24.0,
) -> bool:
    """Applies modernized Metropolis plasma & lightning VFX pass to `out_mp4` atomically.
    Preserves clean pre-VFX AI render (`<stem>__base_novfx.mp4`) for fast CPU re-tuning.
    """
    if not isinstance(plasma_cfg, dict) or not plasma_cfg.get("enabled", True) or not out_mp4.is_file():
        return False

    if cv2 is None or np is None:
        from .media_utils import auto_detect_wgp_root
        wgp = auto_detect_wgp_root()
        venv_py = (wgp / "venv" / "Scripts" / "python.exe") if wgp else None
        if venv_py and venv_py.is_file():
            helper = (
                "import json, sys; from pathlib import Path; "
                "sys.path.insert(0, str(Path(sys.argv[1]).resolve())); "
                "from work.pipeline.metropolis_vfx import apply_metropolis_plasma_video; "
                "ok = apply_metropolis_plasma_video(Path(sys.argv[2]), Path(sys.argv[3]), json.loads(sys.argv[4]), float(sys.argv[5])); "
                "sys.exit(0 if ok else 1)"
            )
            ws_root = Path(__file__).resolve().parents[2]
            res = subprocess.run(
                [str(venv_py), "-c", helper, str(ws_root), str(ffmpeg), str(out_mp4), json.dumps(plasma_cfg), str(fps)],
                capture_output=True, text=True,
            )
            if res.stdout:
                print(res.stdout.rstrip(), flush=True)
            return res.returncode == 0
        print("  [MetropolisVFX] Warning: cv2/numpy unavailable; skipped VFX pass.", flush=True)
        return False

    base_copy = out_mp4.with_name(f"{out_mp4.stem}__base_novfx.mp4")
    use_cached_base = bool(plasma_cfg.get("use_cached_base", False)) and base_copy.is_file()
    src_mp4 = base_copy if use_cached_base else out_mp4
    if not use_cached_base:
        try:
            shutil.copy2(out_mp4, base_copy)
        except OSError:
            pass

    cap = cv2.VideoCapture(str(src_mp4))
    if not cap.isOpened():
        return False
    in_fps = float(cap.get(cv2.CAP_PROP_FPS) or fps or 24.0)
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
    if w <= 0 or h <= 0:
        cap.release()
        return False

    tmp_raw = out_mp4.with_name(f".metrovfx_raw_{os.getpid()}_{out_mp4.name}")
    tmp_final = out_mp4.with_name(f".metrovfx_{os.getpid()}_{out_mp4.name}")
    writer = cv2.VideoWriter(str(tmp_raw), cv2.VideoWriter_fourcc(*"mp4v"), in_fps, (w, h))
    try:
        idx = 0
        prev_matte = None
        while True:
            ok, fr = cap.read()
            if not ok or fr is None:
                break
            out_fr, prev_matte = render_metropolis_vfx_frame(fr, idx / in_fps, idx, plasma_cfg, prev_matte=prev_matte)
            writer.write(out_fr)
            idx += 1
        cap.release()
        writer.release()

        if idx == 0 or not tmp_raw.is_file():
            return False

        cmd = [
            str(ffmpeg), "-y", "-v", "error",
            "-i", str(tmp_raw),
            "-i", str(src_mp4),
            "-map", "0:v:0", "-map", "1:a?",
            "-map_metadata", "1",
            "-c:v", "libx264", "-crf", "14", "-preset", "fast", "-pix_fmt", "yuv420p",
            "-c:a", "copy", "-shortest",
            str(tmp_final),
        ]
        res = subprocess.run(cmd, capture_output=True)
        if res.returncode == 0 and tmp_final.is_file() and tmp_final.stat().st_size > 1000:
            tmp_final.replace(out_mp4)
            print(f"  [MetropolisVFX] Applied volumetric v3 plasma/lightning pass ({idx}f, mode={plasma_cfg.get('mode', 'wide')}) -> {out_mp4.name}", flush=True)
            return True
        return False
    finally:
        for obj in (cap, writer):
            try:
                obj.release()
            except Exception:
                pass
        tmp_raw.unlink(missing_ok=True)
        tmp_final.unlink(missing_ok=True)
