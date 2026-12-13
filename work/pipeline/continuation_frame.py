"""Single-frame chunk continuation via image_start (avoids Wan2GP's video_source tail-read path).

With a 1-frame overlap (Wan 2.2 i2v / ti2v), continuing from a `video_source` tail clip is
semantically identical to an image-to-video start from that clip's last frame. Wan2GP's
continuation path (`wgp.py` `prefix_video = preprocess_video(...).permute(...)`) can receive
zero decoded frames from a 1-frame tail clip and crash with
"'NoneType' object has no attribute 'permute'", so we hand the model the frame as an image.
"""

from __future__ import annotations

import subprocess
from pathlib import Path


def extract_last_frame_png(video_source: Path) -> Path | None:
    src = Path(video_source)
    if not src.is_file():
        return None
    out = src.with_name(f"{src.stem}_last.png")
    if out.is_file() and out.stat().st_size > 1000 and out.stat().st_mtime >= src.stat().st_mtime:
        return out
    from .media_utils import resolve_ffmpeg_path
    ffmpeg = resolve_ffmpeg_path(src.parent, "", None)
    for pre in (["-sseof", "-0.5"], []):
        try:
            subprocess.run(
                [str(ffmpeg), "-y", *pre, "-i", str(src), "-an", "-update", "1", "-frames:v", "999", str(out)],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120,
            )
        except Exception:
            continue
        if out.is_file() and out.stat().st_size > 1000:
            return out
    return None


def apply_single_frame_continuation(task: dict, video_source: Path, has_end: bool = False) -> bool:
    """Rewrites `task` to start from the tail clip's last frame. Returns False if extraction failed."""
    png = extract_last_frame_png(Path(video_source))
    if png is None:
        return False
    task.pop("video_source", None)
    task["image_start"] = str(png)
    task["image_prompt_type"] = "SE" if (has_end and task.get("image_end")) else "S"
    task["sliding_window_overlap"] = 1
    return True
