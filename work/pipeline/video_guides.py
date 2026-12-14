"""Scene & chunk Reference Video (Ref2VA V-U) and Control Video (GV / ControlNet) helpers."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .fal_catalog import is_ref2va_spec
from .media_utils import _file_sha256, resolve_path


def supports_end_anchor_for_task(
    rspec: dict,
    sc: dict | None = None,
    ch: dict | None = None,
    *,
    is_ref2va: bool | None = None,
) -> bool:
    """Resolves whether `anchor_end` is enabled, honoring opt-in scene/chunk `use_end_anchor`."""
    if isinstance(ch, dict) and "use_end_anchor" in ch and ch.get("use_end_anchor") is not None:
        return bool(ch["use_end_anchor"])
    if isinstance(sc, dict) and "use_end_anchor" in sc and sc.get("use_end_anchor") is not None:
        return bool(sc["use_end_anchor"])
    ref_flag = is_ref2va_spec(rspec) if is_ref2va is None else bool(is_ref2va)
    return bool(rspec.get("supports_end_anchor", not ref_flag))


def _pick_field(key: str, sc: dict | None, ch: dict | None) -> Any:
    if isinstance(ch, dict) and key in ch:
        return ch.get(key)
    if isinstance(sc, dict) and key in sc:
        return sc.get(key)
    return None


def _merge_vpt_flags(existing: str, extra: str) -> str:
    out = str(extra or "").strip()
    for c in str(existing or "").strip():
        if c not in out:
            out += c
    return out


def resolve_scene_video_guide(
    project_dir: Path,
    rspec: dict,
    sc: dict | None = None,
    ch: dict | None = None,
) -> dict[str, Any] | None:
    """Resolves optional scene/chunk `control_video` (GV/ControlNet) or `reference_video` (Ref2VA V-U)."""
    raw_ctrl = str(_pick_field("control_video", sc, ch) or "").strip()
    if raw_ctrl:
        ctrl_path = resolve_path(project_dir, raw_ctrl)
        vpt = str(_pick_field("control_video_prompt_type", sc, ch) or "GV").strip() or "GV"
        raw_mask = str(_pick_field("control_mask", sc, ch) or "").strip()
        mask_path = resolve_path(project_dir, raw_mask) if raw_mask else None
        if mask_path and "A" not in vpt:
            vpt = f"{vpt}A"
        raw_ds = _pick_field("denoising_strength", sc, ch)
        ds = float(raw_ds) if raw_ds is not None else (0.55 if "G" in vpt else 1.0)
        raw_ms = _pick_field("masking_strength", sc, ch)
        ms = float(raw_ms) if raw_ms is not None else 1.0
        return {
            "mode": "control",
            "video_guide": ctrl_path,
            "video_mask": mask_path,
            "video_prompt_type": vpt,
            "denoising_strength": round(max(0.0, min(1.0, ds)), 4),
            "masking_strength": round(max(0.0, min(1.0, ms)), 4),
        }

    raw_ref = str(_pick_field("reference_video", sc, ch) or "").strip()
    if raw_ref and (is_ref2va_spec(rspec) or bool(rspec.get("supports_reference_video"))):
        ref_path = resolve_path(project_dir, raw_ref)
        vpt = str(_pick_field("reference_video_prompt_type", sc, ch) or "V-U").strip() or "V-U"
        return {
            "mode": "reference",
            "video_guide": ref_path,
            "video_mask": None,
            "video_prompt_type": vpt,
        }
    return None


def apply_video_guide_to_task(
    task: dict,
    project_dir: Path,
    rspec: dict,
    sc: dict | None = None,
    ch: dict | None = None,
) -> None:
    """Mutates `task` in place with scene/chunk `control_video` or `reference_video` Wan2GP settings."""
    if task.get("video_guide"):
        return
    info = resolve_scene_video_guide(project_dir, rspec, sc=sc, ch=ch)
    if not info:
        return
    vg = Path(info["video_guide"])
    if not vg.is_file():
        print(f"  [VideoGuide] Warning: configured {info['mode']} video not found: {vg}", flush=True)
        return
    task["video_guide"] = str(vg)
    task["video_prompt_type"] = _merge_vpt_flags(str(task.get("video_prompt_type") or ""), info["video_prompt_type"])
    if info["mode"] == "control":
        task["denoising_strength"] = info["denoising_strength"]
        task["masking_strength"] = info["masking_strength"]
        vm = info.get("video_mask")
        if vm and Path(vm).is_file():
            task["video_mask"] = str(vm)


def video_guide_hash_payload(
    project_dir: Path,
    rspec: dict,
    sc: dict | None = None,
    ch: dict | None = None,
) -> dict[str, Any]:
    """Returns compact hash fields when `reference_video`, `control_video`, or `use_end_anchor` is set."""
    out: dict[str, Any] = {}
    info = resolve_scene_video_guide(project_dir, rspec, sc=sc, ch=ch)
    if info:
        vg = Path(info["video_guide"])
        out["vg_mode"] = info["mode"]
        out["vg_vpt"] = info["video_prompt_type"]
        out["vg_name"] = vg.name
        out["vg_sha"] = _file_sha256(vg) if vg.is_file() else f"missing:{vg.name}"
        if info["mode"] == "control":
            out["vg_ds"] = info["denoising_strength"]
            out["vg_ms"] = info["masking_strength"]
            vm = info.get("video_mask")
            if vm:
                vmp = Path(vm)
                out["vg_mask"] = _file_sha256(vmp) if vmp.is_file() else f"missing:{vmp.name}"
    raw_uea = _pick_field("use_end_anchor", sc, ch)
    if raw_uea is not None:
        out["use_end_anchor"] = bool(raw_uea)
    return out
