"""Background CPU pipeline for incremental chunk normalization while GPU renders next chunks."""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .media_utils import probe_video_duration
from .seam_normalize import (
    measure_laplacian_texture_energy,
    normalize_chunk_against_predecessor,
    normalize_seam_settings,
)


def chunk_paths(ctx: Any, sid: str, out_name: str, cid: str) -> dict[str, Path]:
    """Resolves per-chunk staging paths under `renders/chunks/<sid>`."""
    cdir = ctx.renders_dir / "chunks" / sid
    return {
        "dir": cdir,
        "state": cdir / "chunk_state.json",
        "raw": cdir / f".raw_{out_name}__{cid}.mp4",
        "mp4": cdir / f"{out_name}__{cid}.mp4",
        "tail": cdir / f"{out_name}__{cid}_tail.mp4",
        "strip": cdir / f"{out_name}__{cid}_strip.jpg",
    }


def gen_chunk_strip(ffmpeg: Path, mp4_path: Path, strip_path: Path) -> None:
    """Renders a 5-frame thumbnail strip for a finished chunk clip."""
    if not mp4_path.is_file():
        return
    try:
        dur = max(0.5, float(probe_video_duration(ffmpeg, mp4_path) or 2.0))
        r = 5.0 / dur
        strip_path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [str(ffmpeg), "-y", "-v", "error", "-i", str(mp4_path), "-vf", f"fps={r:.4f},scale=-1:120,tile=5x1", "-frames:v", "1", "-q:v", "3", str(strip_path)],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


class ChunkNormPipeline:
    """Runs sequential chunk color/texture normalization on CPU in parallel with GPU chunk rendering."""

    def __init__(self, ffmpeg: Path, staging_dir: Path, seam_settings: dict | None = None) -> None:
        self.ffmpeg = Path(ffmpeg)
        self.cfg = normalize_seam_settings(seam_settings)
        self.tmp_dir = Path(staging_dir) / f".norm_pipe_{os.getpid()}_{threading.get_ident()}"
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mvg_chunk_norm")
        self._futures: list[Future[tuple[Path, float]]] = []
        self._prev_future: Future[tuple[Path, float]] | None = None
        self._closed = False

    def enqueue(self, chunk_idx: int, chunk_clip: Path, is_cut: bool = False) -> None:
        """Schedules normalization for `chunk_clip` right after it finishes on GPU (or is reused)."""
        if self._closed:
            raise RuntimeError("ChunkNormPipeline already closed")
        src = Path(chunk_clip)
        prev_fut = self._prev_future
        cut_now = (chunk_idx == 1) or bool(is_cut) or (prev_fut is None)
        norm_dst = self.tmp_dir / f"norm_{chunk_idx:02d}_{src.name}"

        def _work() -> tuple[Path, float]:
            if cut_now:
                base_e = measure_laplacian_texture_energy(self.ffmpeg, src) if self.cfg["texture_clamp"] else 0.0
                return src, base_e
            prev_clip, base_e = prev_fut.result()
            out_clip = normalize_chunk_against_predecessor(
                self.ffmpeg,
                src,
                norm_dst,
                prev_final_clip=prev_clip,
                baseline_texture_energy=base_e,
                seam_settings=self.cfg,
            )
            return out_clip, base_e

        fut = self._executor.submit(_work)
        self._futures.append(fut)
        self._prev_future = fut

    def finish(self) -> list[Path]:
        """Waits for all queued CPU chunk normalizations and returns ordered paths."""
        return [fut.result()[0] for fut in self._futures]

    def close(self, cleanup_files: bool = True) -> None:
        """Shuts down background CPU worker and optionally removes staging artifacts."""
        if not self._closed:
            self._closed = True
            for fut in self._futures:
                fut.cancel()
            self._executor.shutdown(wait=True, cancel_futures=True)
        if cleanup_files:
            shutil.rmtree(self.tmp_dir, ignore_errors=True)
