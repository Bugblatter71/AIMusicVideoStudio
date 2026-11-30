"""Chroma studio backdrop whitening for LTX-2.5 Ingredients reference sheets."""

from __future__ import annotations

import collections
import hashlib
import math
import statistics
import subprocess
from pathlib import Path

from .media_utils import resolve_ffmpeg_path


def _file_sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _rgb_hsv_deg(r: int, g: int, b: int) -> tuple[float, float, int]:
    cmax = r if r >= g and r >= b else (g if g >= b else b)
    cmin = r if r <= g and r <= b else (g if g <= b else b)
    delta = cmax - cmin
    if delta == 0 or cmax == 0:
        return 0.0, 0.0, delta
    sat = delta / float(cmax)
    if cmax == r:
        h = 60.0 * (((g - b) / float(delta)) % 6.0)
    elif cmax == g:
        h = 60.0 * (((b - r) / float(delta)) + 2.0)
    else:
        h = 60.0 * (((r - g) / float(delta)) + 4.0)
    return h % 360.0, sat, delta


def _hue_dist_deg(h1: float, h2: float) -> float:
    d = abs(h1 - h2) % 360.0
    return 360.0 - d if d > 180.0 else d


def decode_rgb_bytes(path: Path, ffmpeg_bin: Path | None = None) -> tuple[int, int, bytes] | None:
    """Decodes an image into `(width, height, raw_rgb24_bytes)` via PIL or ffmpeg PPM pipe."""
    try:
        from PIL import Image

        with Image.open(path) as im:
            rgb = im.convert("RGB")
            return rgb.width, rgb.height, rgb.tobytes()
    except ImportError:
        pass
    except Exception:
        return None

    ff = ffmpeg_bin or resolve_ffmpeg_path(Path("."), "", None)
    if not ff or not Path(ff).exists():
        return None
    try:
        res = subprocess.run(
            [str(ff), "-v", "error", "-y", "-i", str(path), "-frames:v", "1", "-f", "image2pipe", "-vcodec", "ppm", "-"],
            capture_output=True,
            check=True,
        )
    except Exception:
        return None
    data = res.stdout
    idx, n, tokens = 0, len(data), []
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
        return None
    try:
        w, h = int(tokens[1]), int(tokens[2])
    except Exception:
        return None
    pix_start = idx + 1
    if w <= 0 or h <= 0 or len(data) < pix_start + w * h * 3:
        return None
    return w, h, data[pix_start : pix_start + w * h * 3]


def _encode_clean_png(w: int, h: int, rgb_bytes: bytearray, out_path: Path, ffmpeg_bin: Path | None) -> bool:
    try:
        from PIL import Image

        Image.frombytes("RGB", (w, h), bytes(rgb_bytes)).save(out_path, format="PNG")
        return True
    except ImportError:
        pass
    except Exception:
        return False

    ff = ffmpeg_bin or resolve_ffmpeg_path(Path("."), "", None)
    if not ff or not Path(ff).exists():
        return False
    try:
        subprocess.run(
            [str(ff), "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-i", "-", "-vcodec", "png", str(out_path)],
            input=bytes(rgb_bytes),
            capture_output=True,
            check=True,
        )
        return out_path.is_file()
    except Exception:
        return False


def _detect_dominant_chroma(raw: bytes, w: int, h: int) -> tuple[float, float, float, float] | None:
    """Returns `(hue_deg, med_r, med_g, med_b)` when >=65% of perimeter shares a saturated chroma hue."""
    samples: list[tuple[int, int, int]] = []
    step_x, step_y = max(1, w // 64), max(1, h // 64)
    for x in range(0, w, step_x):
        for y in (0, 1, h - 2, h - 1):
            off = (y * w + x) * 3
            samples.append((raw[off], raw[off + 1], raw[off + 2]))
    for y in range(0, h, step_y):
        for x in (0, 1, w - 2, w - 1):
            off = (y * w + x) * 3
            samples.append((raw[off], raw[off + 1], raw[off + 2]))

    chroma_pts: list[tuple[float, int, int, int]] = []
    for r, g, b in samples:
        hue, sat, delta = _rgb_hsv_deg(r, g, b)
        if delta >= 36 and sat >= 0.35:
            chroma_pts.append((hue, r, g, b))
    if len(chroma_pts) / max(1, len(samples)) < 0.65:
        return None

    bins: dict[int, list[tuple[float, int, int, int]]] = collections.defaultdict(list)
    for pt in chroma_pts:
        bins[int(pt[0] // 15) % 24].append(pt)
    best_bin = max(bins.values(), key=len)
    sin_s = sum(math.sin(math.radians(pt[0])) for pt in best_bin)
    cos_s = sum(math.cos(math.radians(pt[0])) for pt in best_bin)
    hue0 = math.degrees(math.atan2(sin_s, cos_s)) % 360.0

    consistent = [pt for pt in chroma_pts if _hue_dist_deg(pt[0], hue0) <= 28.0]
    if len(consistent) / max(1, len(chroma_pts)) < 0.70:
        return None
    return (
        hue0,
        statistics.median(pt[1] for pt in consistent),
        statistics.median(pt[2] for pt in consistent),
        statistics.median(pt[3] for pt in consistent),
    )


def clean_chroma_backdrop_ref(path: Path, cache_dir: Path, ffmpeg_bin: Path | None = None) -> Path:
    """Whitens uniform saturated chroma backdrops (e.g. purple/green screens) for LTX-2.5 Ingredients sheets."""
    if not path.is_file():
        return path
    src_hash = _file_sha(path)[:16]
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached_out = cache_dir / f"clean_{src_hash}_v1.png"
    if cached_out.is_file():
        return cached_out

    decoded = decode_rgb_bytes(path, ffmpeg_bin)
    if decoded is None:
        return path
    w, h, raw = decoded
    if w < 16 or h < 16:
        return path

    dom = _detect_dominant_chroma(raw, w, h)
    if dom is None:
        return path
    hue0, ref_r, ref_g, ref_b = dom

    buf = bytearray(raw)
    n_pix = w * h

    def _is_bg_rgb(r: int, g: int, b: int) -> bool:
        hue, sat, delta = _rgb_hsv_deg(r, g, b)
        if delta < 28 or sat < 0.30:
            return False
        if _hue_dist_deg(hue, hue0) > 36.0:
            return False
        return (abs(r - ref_r) + abs(g - ref_g) + abs(b - ref_b)) <= 210

    visited = bytearray(n_pix)
    bg_mask = bytearray(n_pix)
    q: collections.deque[int] = collections.deque()

    def _seed(idx: int) -> None:
        visited[idx] = 1
        bg_mask[idx] = 1
        q.append(idx)

    for x in range(w):
        for idx in (x, (h - 1) * w + x):
            if not visited[idx] and _is_bg_rgb(buf[idx * 3], buf[idx * 3 + 1], buf[idx * 3 + 2]):
                _seed(idx)
    for y in range(1, h - 1):
        for idx in (y * w, y * w + (w - 1)):
            if not visited[idx] and _is_bg_rgb(buf[idx * 3], buf[idx * 3 + 1], buf[idx * 3 + 2]):
                _seed(idx)

    # Also seed enclosed pockets (e.g. arm-to-torso gaps) tightly matching the backdrop hue
    for idx in range(n_pix):
        if visited[idx]:
            continue
        off = idx * 3
        r, g, b = buf[off], buf[off + 1], buf[off + 2]
        hue, sat, delta = _rgb_hsv_deg(r, g, b)
        if delta >= 48 and sat >= 0.48 and _hue_dist_deg(hue, hue0) <= 20.0:
            if (abs(r - ref_r) + abs(g - ref_g) + abs(b - ref_b)) <= 165:
                _seed(idx)

    while q:
        idx = q.popleft()
        x, y = idx % w, idx // w
        neighbors = []
        if x > 0:
            neighbors.append(idx - 1)
        if x + 1 < w:
            neighbors.append(idx + 1)
        if y > 0:
            neighbors.append(idx - w)
        if y + 1 < h:
            neighbors.append(idx + w)
        for nb in neighbors:
            if not visited[nb]:
                visited[nb] = 1
                off = nb * 3
                if _is_bg_rgb(buf[off], buf[off + 1], buf[off + 2]):
                    bg_mask[nb] = 1
                    q.append(nb)

    bg_count = bg_mask.count(1)
    fg_frac = 1.0 - (bg_count / float(n_pix))
    if fg_frac < 0.12 or (bg_count / float(n_pix)) < 0.08:
        return path

    # Remove 1-px chroma spill halo along subject boundary
    fringe: list[int] = []
    for idx in range(n_pix):
        if bg_mask[idx]:
            continue
        x, y = idx % w, idx // w
        if (
            (x > 0 and bg_mask[idx - 1])
            or (x + 1 < w and bg_mask[idx + 1])
            or (y > 0 and bg_mask[idx - w])
            or (y + 1 < h and bg_mask[idx + w])
        ):
            off = idx * 3
            hue, sat, delta = _rgb_hsv_deg(buf[off], buf[off + 1], buf[off + 2])
            if delta >= 18 and sat >= 0.22 and _hue_dist_deg(hue, hue0) <= 42.0:
                fringe.append(idx)

    for idx in range(n_pix):
        if bg_mask[idx]:
            off = idx * 3
            buf[off] = buf[off + 1] = buf[off + 2] = 255
    for idx in fringe:
        off = idx * 3
        buf[off] = buf[off + 1] = buf[off + 2] = 255

    tmp_out = cached_out.with_name(f".tmp_{cached_out.name}")
    if _encode_clean_png(w, h, buf, tmp_out, ffmpeg_bin):
        try:
            tmp_out.replace(cached_out)
            return cached_out
        except Exception:
            if cached_out.is_file():
                return cached_out
    return path
