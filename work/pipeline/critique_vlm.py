"""Tier 1 local vision checklist QA for rendered scenes and anchors (Qwen3-VL via Wan2GP).

Two halves:
- Pure-Python checklist builders & Wan2GP subprocess runner imported by Studio / CLI (no torch).
- `main()` runs inside the Wan2GP venv (`python critique_vlm.py --job job.json --out out.json`),
  auto-selecting Qwen3-VL-4B (8 GB GPUs e.g. RTX 3070) or Qwen3-VL-8B (>=13.5 GB VRAM e.g. RTX 4080),
  loading int8_convrot via mmgp, and scoring yes/no logits in a single forward pass per question.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

VLM_CATALOG: dict[str, tuple[str, str]] = {
    "4b": ("Qwen3-VL-4B-Instruct", "Qwen3-VL-4B-Instruct_int8_convrot.safetensors"),
    "8b": ("Qwen3-VL-8B-Instruct", "Qwen3-VL-8B-Instruct_int8_convrot.safetensors"),
}
VLM_FOLDER, VLM_FILE = VLM_CATALOG["4b"]
MAX_PIXELS = 448 * 448
SINGLE_MAX_PIXELS = 560 * 560

# Negative-prompt phrases worth turning into visual "should NOT be visible" checks (others are skipped)
_NEG_CHECK_TERMS: tuple[tuple[str, str], ...] = (
    ("earring", "Is anyone wearing earrings?"),
    ("teeth", "Are teeth clearly visible?"),
    ("watermark", "Is there any visible text, logo or watermark?"),
    ("doorway", "Is a doorway visible?"),
    ("railing", "Is a railing visible?"),
    ("sleeveless", "Is the woman's upper arm bare (sleeveless)?"),
    ("bare upper arms", "Is the woman's upper arm bare (sleeveless)?"),
    ("glowing robot eyes", "Are the robot's eyes glowing?"),
    ("lit eyes on robot", "Are the robot's eyes glowing?"),
    ("unlit eyes", "Are the robot's eyes dark and unlit?"),
    ("dark eyes", "Are the robot's eyes dark and unlit?"),
    ("church saints", "Are religious figures or saints visible in stained glass?"),
    ("wooden doorway", "Is a wooden doorway visible?"),
    ("crowd", "Is a crowd of people visible?"),
    ("extra limb", "Are any extra arms, hands, or distorted limbs visible?"),
    ("melted", "Is any face or body severely distorted or melted?"),
)

_UNLIT_EYE_HINTS = ("glowing robot eyes", "lit eyes on robot", "dark unlit eyes", "dark, unlit eyes", "powered-down", "unlit eyes")
_COLOR_WORLD_HINTS = ("full-color", "full color", "full-colour", "vivid", "golden", "sapphire", "emerald")
_TRANSITION_COLOR_RE = re.compile(r"\b(?:black-and-white|monochrome|greyscale|grayscale|selective[- ]color|metamorphosis|transmut\w*)\b", re.I)
_POS_CROWD_RE = re.compile(r"(?<!\bno\s)(?<!\bzero\s)\b(?:multitude|citizens|amphitheater|rows\s+of|aisle\s+of|spectators|audience|marchers|crowds?\s+of)\b", re.I)
_STANDALONE_CROWD_NEG_RE = re.compile(r"(?:^|,)\s*(?:no\s+|zero\s+|extra\s+)?crowds?\b", re.I)
_ANCHOR_SUBJECT_RE = re.compile(r"(?<!\bno\s)(?<!\bzero\s)\b(?:woman|man|person|maria|robot|android|portrait|singer|standing|running|sitting|kneeling)\b", re.I)


def _anchor_has_character(anchor_cfg: dict | None, characters: dict | None = None) -> bool:
    """True when an anchor prompt depicts a foreground character/person rather than a pure architectural/landscape vista."""
    if not isinstance(anchor_cfg, dict):
        return False
    raw = str(anchor_cfg.get("prompt") or "")
    if not raw:
        return False
    for cid, ent in (characters or {}).items():
        if not isinstance(ent, dict):
            continue
        if str(ent.get("kind") or "character").lower() in ("object", "ensemble", "location", "prop"):
            continue
        tags = {f"@{cid}"} | {str((lk or {}).get("tag") or "") for lk in (ent.get("looks") or {}).values() if isinstance(lk, dict)}
        if any(t and t in raw for t in tags):
            return True
    cleaned = re.sub(r"\([^)]*\b(?:no|zero)\b[^)]*\)", " ", raw, flags=re.I)
    cleaned = re.sub(r"\b(?:strictly\s+)?(?:no|zero)\s+[^,.;)\n]{1,40}", " ", cleaned, flags=re.I)
    return bool(_ANCHOR_SUBJECT_RE.search(cleaned))


def _norm_q(q: str) -> str:
    return re.sub(r"\s+", " ", str(q or "").strip())


def _add(checks: list[dict], seen: set[str], question: str, expect: str, source: str) -> None:
    q = _norm_q(question)
    if not q or q.lower() in seen:
        return
    seen.add(q.lower())
    checks.append({"q": q, "expect": "yes" if str(expect).lower().startswith("y") else "no", "source": source})


def _character_checks(text: str, characters: dict | None, checks: list[dict], seen: set[str], chunk_texts: list[str] | None = None, neg_text: str = "") -> None:
    text_l = text.lower()
    neg_l = neg_text.lower()
    for cid, ent in (characters or {}).items():
        if not isinstance(ent, dict):
            continue
        tags = {f"@{cid}"} | {str((lk or {}).get("tag") or "") for lk in (ent.get("looks") or {}).values() if isinstance(lk, dict)}
        if not any(t and t in text for t in tags):
            continue
        if chunk_texts and len(chunk_texts) > 1 and not all(any(t and t in ct for t in tags) for ct in chunk_texts):
            continue
        for c in ent.get("critique_checks") or []:
            if isinstance(c, dict) and c.get("q"):
                _add(checks, seen, c["q"], c.get("expect", "yes"), f"character:{cid}")
        traits = " ".join(str(x) for x in (ent.get("physical_traits"), *[(lk or {}).get("description") for lk in (ent.get("looks") or {}).values() if isinstance(lk, dict)]) if x).lower()
        suppress_glow = bool(re.search(r"\b(?:glowing\s+robot\s+eyes|lit\s+eyes)\b", neg_l)) or bool(
            re.search(r"\b(?:dark,?\s*unlit\s+eyes|powered-down)\b", text_l)
        )
        if "glowing" in traits and "eye" in traits and "robot" in cid.lower() and not suppress_glow:
            _add(checks, seen, "Are the robot's eyes glowing?", "yes", f"character:{cid}")


def build_scene_checklist(sc: dict, characters: dict | None = None, max_checks: int = 10) -> list[dict]:
    """Derives yes/no visual checks for a scene from explicit `critique_checks`, filters, negatives, @characters, and artifact guards."""
    checks: list[dict] = []
    seen: set[str] = set()
    for c in sc.get("critique_checks") or []:
        if isinstance(c, dict) and c.get("q"):
            _add(checks, seen, c["q"], c.get("expect", "yes"), "scene")
    filters = sc.get("filters") if isinstance(sc.get("filters"), dict) else {}
    ch_texts = [str(c.get("prompt") or "") for c in (sc.get("chunks") or []) if isinstance(c, dict) and c.get("prompt")]
    text = " ".join(str(x) for x in (sc.get("prompt"), *ch_texts) if x)
    neg = str(sc.get("negative_prompt") or "").lower()
    if filters.get("monochrome") or filters.get("greyscale"):
        _add(checks, seen, "Is the image entirely black-and-white with no color?", "yes", "filters")
    elif not filters.get("selective_color_crt") and any(h in text.lower() for h in _COLOR_WORLD_HINTS) and not _TRANSITION_COLOR_RE.search(text):
        _add(checks, seen, "Is the image in full color?", "yes", "prompt")
    _character_checks(text, characters, checks, seen, chunk_texts=ch_texts, neg_text=neg)
    pos_glow_eyes = "are the robot's eyes glowing?" in seen
    pos_crowd_intent = bool(_POS_CROWD_RE.search(text))
    for term, q in _NEG_CHECK_TERMS:
        if not re.search(rf"\b{re.escape(term)}", neg):
            continue
        if re.search(rf"\b(?:frozen|static|motionless)\s+{re.escape(term)}", neg):
            continue
        if term == "crowd" and (pos_crowd_intent or not _STANDALONE_CROWD_NEG_RE.search(neg)):
            continue
        if pos_glow_eyes and q == "Are the robot's eyes dark and unlit?":
            continue
        _add(checks, seen, q, "no", "negative_prompt")
    _add(checks, seen, "Is any face, hand, or body severely distorted, melted, or malformed?", "no", "quality")
    return checks[:max_checks]


def build_anchor_checklist(anchor: dict, characters: dict | None = None, max_checks: int = 8) -> list[dict]:
    """Same derivation for a Stage 1 anchor image definition."""
    pseudo = {
        "prompt": anchor.get("prompt"),
        "negative_prompt": anchor.get("negative_prompt"),
        "critique_checks": anchor.get("critique_checks"),
        "filters": {"monochrome": True} if ("monochrome" in str(anchor.get("prompt") or "").lower() or "greyscale" in str(anchor.get("prompt") or "").lower()) else {},
    }
    return build_scene_checklist(pseudo, characters, max_checks=max_checks)


def build_pair_checks() -> list[dict]:
    return [{"q": "Do these two images show the same location and setting?", "expect": "yes", "source": "anchor_pair"}]


def find_wgp_root(ctx: Any = None) -> Path | None:
    """Finds Wan2GP app directory carrying ckpts/ and venv/."""
    raw_cfg = (getattr(ctx, "raw", None) or getattr(ctx, "cfg", None) or {}) if ctx else {}
    cands: list[Path] = []
    for raw in (getattr(ctx, "wgp_root", None), getattr(ctx, "wgp_dir", None), raw_cfg.get("wgp_dir"),
                (raw_cfg.get("environment") or {}).get("wgp_root"), os.environ.get("WGP_DIR"),
                r"D:\pinokio\api\wan.git\app", str(Path(__file__).resolve().parents[1] / "Wan2GP")):
        if raw:
            cands.append(Path(raw))
    for p in cands:
        if (p / "ckpts").is_dir():
            return p
    return None


def find_wgp_python(wgp_root: Path | None = None) -> Path | None:
    """Finds the Wan2GP Python executable (contains torch + mmgp + transformers)."""
    roots = [wgp_root] if wgp_root else []
    r0 = find_wgp_root()
    if r0 and r0 not in roots:
        roots.append(r0)
    for r in roots:
        if not r:
            continue
        for rel in ("venv/Scripts/python.exe", "venv/bin/python"):
            exe = r / rel
            if exe.is_file():
                return exe
    return None


def _resolve_vlm_config_path(folder: Path) -> Path | None:
    """Returns config.json or config_legacy.json inside a Qwen3-VL checkpoint folder."""
    for name in ("config.json", "config_legacy.json"):
        p = folder / name
        if p.is_file():
            return p
    return None


def _load_vlm_tokenizer(folder: Path):
    """Loads tokenizer from standard config or Wan2GP *_legacy.json exports."""
    from transformers import AutoTokenizer
    if (folder / "tokenizer.json").is_file() or (folder / "tokenizer_config.json").is_file():
        return AutoTokenizer.from_pretrained(str(folder), local_files_only=True, extra_special_tokens={})
    tok_leg = folder / "tokenizer_legacy.json"
    cfg_leg = folder / "tokenizer_config_legacy.json"
    if tok_leg.is_file() and cfg_leg.is_file():
        from transformers import Qwen2TokenizerFast
        tcfg = json.loads(cfg_leg.read_text(encoding="utf-8"))
        for key in ("tokenizer_class", "processor_class", "added_tokens_decoder"):
            tcfg.pop(key, None)
        tcfg["extra_special_tokens"] = {}
        return Qwen2TokenizerFast(tokenizer_file=str(tok_leg), **tcfg)
    return AutoTokenizer.from_pretrained(str(folder), local_files_only=True, extra_special_tokens={})


def _ckpt_has_output_head(ckpt_path: Path, folder: Path) -> bool:
    """False when config sets tie_word_embeddings=false but the safetensors file omits lm_head."""
    cfg_p = _resolve_vlm_config_path(folder)
    if cfg_p is None:
        return True
    try:
        cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
    except Exception:
        return True
    tied = cfg.get("tie_word_embeddings")
    if tied is None and isinstance(cfg.get("text_config"), dict):
        tied = cfg["text_config"].get("tie_word_embeddings")
    if tied is not False:
        return True
    if ckpt_path.suffix != ".safetensors" or not ckpt_path.is_file():
        return False
    try:
        import struct
        with ckpt_path.open("rb") as f:
            hdr_len = struct.unpack("<Q", f.read(8))[0]
            if hdr_len > 32 * 1024 * 1024:
                return False
            hdr = json.loads(f.read(hdr_len).decode("utf-8"))
        return any("lm_head" in k for k in hdr)
    except Exception:
        return False


def select_vlm_spec(wgp_root: Path, requested: str | None = None, total_vram_gb: float | None = None) -> tuple[str, str]:
    """Selects Qwen3-VL-8B on >=13.5 GB GPUs when an output head is available, else Qwen3-VL-4B."""
    ckpts = wgp_root / "ckpts"
    req = str(requested or "").strip()
    if req:
        low = req.lower()
        for key, (fld, fn) in VLM_CATALOG.items():
            if low == key or req == fld:
                if (ckpts / fld / fn).is_file() and _ckpt_has_output_head(ckpts / fld / fn, ckpts / fld):
                    return fld, fn
        sub = ckpts / req
        if sub.is_dir():
            files = sorted(sub.glob("*int8_convrot*.safetensors")) or sorted(sub.glob("*.safetensors"))
            if files and _ckpt_has_output_head(files[0], sub):
                return req, files[0].name
    if total_vram_gb is not None and total_vram_gb >= 13.5:
        fld8, fn8 = VLM_CATALOG["8b"]
        if (ckpts / fld8 / fn8).is_file() and _ckpt_has_output_head(ckpts / fld8 / fn8, ckpts / fld8):
            return fld8, fn8
    return VLM_CATALOG["4b"]


# ----------------------------------------------------------------------------------------------
# Wan2GP-venv runtime (torch / mmgp imported lazily so the module stays importable everywhere)
# ----------------------------------------------------------------------------------------------

class _LocalVLM:
    def __init__(self, wgp_root: Path, device: str | None = None, model_name: str | None = None):
        sys.path.insert(0, str(wgp_root))
        os.chdir(str(wgp_root))
        import torch
        from torch import nn
        from mmgp import offload, quant_router
        offload.shared_state["_attention"] = "sdpa"
        offload.shared_state.setdefault("_attention_fallback", "sdpa")
        for handler in ("shared.qtypes.int8_convrot", "shared.qtypes.scaled_fp8"):
            try:
                quant_router.register_handler(handler)
            except Exception:
                pass
        try:
            from shared.kernels import int8_backend  # noqa: F401  (registers INT8 matmul backends)
        except Exception:
            pass
        from transformers import Qwen2VLImageProcessor
        from models.ideogram4.qwen3_vl_configuration import Qwen3VLConfig
        from models.ideogram4.qwen3_vl_transformers import Qwen3VLModel, Qwen3VLTextModel, Qwen3VLVisionModel
        from models.fibo2.encoder import FiboProcessor

        self.torch = torch
        self.device = device or ("cuda" if torch.cuda.is_available() else "cpu")
        if self.device == "cpu":
            raise RuntimeError("Local Qwen3-VL int8_convrot requires CUDA; run only when GPU is idle.")
        total_gb = torch.cuda.get_device_properties(0).total_memory / (1024 ** 3)
        self.model_folder, vlm_file = select_vlm_spec(wgp_root, requested=model_name, total_vram_gb=total_gb)
        folder = wgp_root / "ckpts" / self.model_folder
        cfg_path = _resolve_vlm_config_path(folder) or (folder / "config.json")
        cfg = Qwen3VLConfig.from_json_file(str(cfg_path))
        self.cfg = cfg

        class _VLM(nn.Module):
            get_rope_index = Qwen3VLModel.get_rope_index

            def __init__(self, config):
                super().__init__()
                self.config = config
                self.visual = Qwen3VLVisionModel._from_config(config.vision_config)
                self.language_model = Qwen3VLTextModel(config.text_config)
                if getattr(config, "tie_word_embeddings", True) is False or getattr(config.text_config, "tie_word_embeddings", True) is False:
                    self.lm_head = nn.Linear(config.text_config.hidden_size, config.text_config.vocab_size, bias=False)
                else:
                    self.lm_head = None

        try:
            from accelerate import init_empty_weights
            with init_empty_weights(include_buffers=True):
                model = _VLM(cfg)
        except Exception:
            model = _VLM(cfg)
        for mod in (getattr(model.visual, "rotary_pos_emb", None), getattr(model.language_model, "rotary_emb", None)):
            if mod is not None and hasattr(mod, "reset_inv_freq"):
                mod.reset_inv_freq()
        model.requires_grad_(False)
        ckpt_path = folder / vlm_file
        if not _ckpt_has_output_head(ckpt_path, folder):
            raise RuntimeError(f"VLM checkpoint {vlm_file} omits untied lm_head weights required for yes/no scoring.")
        offload.load_model_data(model, str(ckpt_path), writable_tensors=False, default_dtype=torch.bfloat16)
        model.eval().requires_grad_(False)
        self._offload = None
        free_b, _ = torch.cuda.mem_get_info(0)
        need_b = ckpt_path.stat().st_size + 600 * 1024 * 1024
        try:
            if free_b < need_b:
                raise torch.OutOfMemoryError("insufficient free VRAM for unoffloaded residency")
            model.to(self.device)
        except torch.OutOfMemoryError:
            torch.cuda.empty_cache()
            budget_mb = max(1800, int(torch.cuda.mem_get_info(0)[0] / (1024 * 1024)) - 700)
            self._offload = offload.all({"visual": model.visual, "language_model": model.language_model},
                                        pinnedMemory=False, quantizeTransformer=False, budgets={"*": budget_mb})
        self.model = model
        self.tokenizer = _load_vlm_tokenizer(folder)
        img_proc = Qwen2VLImageProcessor(
            patch_size=16, temporal_patch_size=2, merge_size=2, image_mean=[0.5, 0.5, 0.5], image_std=[0.5, 0.5, 0.5],
            min_pixels=64 * 64, max_pixels=SINGLE_MAX_PIXELS,
        )
        self.processor = FiboProcessor(img_proc, self.tokenizer)
        self.yes_ids = sorted({i for w in ("yes", "Yes", " yes", " Yes", "YES") for i in self.tokenizer.encode(w, add_special_tokens=False)[:1]})
        self.no_ids = sorted({i for w in ("no", "No", " no", " No", "NO") for i in self.tokenizer.encode(w, add_special_tokens=False)[:1]})
        self._vis_cache: dict[tuple[int, ...], Any] = {}

    def close(self) -> None:
        if self._offload is not None:
            try:
                self._offload.release()
            except Exception:
                pass
            self._offload = None
        try:
            self.torch.cuda.empty_cache()
        except Exception:
            pass

    def _last_hidden(self, images: list, question: str):
        torch = self.torch
        vis = "".join("<|vision_start|><|image_pad|><|vision_end|>" for _ in images)
        prompt = (
            "<|im_start|>system\nYou are a careful visual QA inspector for film frames. Inspect image details carefully before answering only yes or no.<|im_end|>\n"
            f"<|im_start|>user\n{vis}{question} Answer yes or no.<|im_end|>\n<|im_start|>assistant\n"
        )
        inputs = self.processor(text=[prompt], images=images or None, return_tensors="pt").to(self.device)
        ids, mask = inputs["input_ids"], inputs["attention_mask"]
        lm = self.model.language_model
        with torch.inference_mode(), torch.autocast(device_type="cuda", dtype=torch.bfloat16):
            embeds, vmask, deep = None, None, None
            if images:
                key = tuple(id(im) for im in images)
                cached = self._vis_cache.get(key)
                if cached is None:
                    cached = self.model.visual(inputs["pixel_values"].to(torch.bfloat16), grid_thw=inputs["image_grid_thw"])
                    self._vis_cache[key] = cached
                vision, deep = cached
                embeds = lm.embed_tokens(ids)
                vmask = ids == self.cfg.image_token_id
                embeds = embeds.masked_scatter(vmask.unsqueeze(-1).expand_as(embeds), vision.to(embeds.dtype))
                positions, _ = self.model.get_rope_index(ids, image_grid_thw=inputs["image_grid_thw"], attention_mask=mask)
            else:
                positions = None
            out = lm(input_ids=ids if embeds is None else None, inputs_embeds=embeds, attention_mask=mask,
                     position_ids=positions, use_cache=False, visual_pos_masks=vmask, deepstack_visual_embeds=deep)
            return out.last_hidden_state[0, -1].float()

    def ask(self, images: list, question: str) -> dict[str, Any]:
        torch = self.torch
        h = self._last_hidden(images, question)
        head = getattr(self.model, "lm_head", None)
        emb = head.weight if head is not None else self.model.language_model.embed_tokens.weight
        ids = self.yes_ids + self.no_ids
        logits = torch.stack([(emb[i].float().to(h.device) * h).sum() for i in ids])
        y = torch.logsumexp(logits[: len(self.yes_ids)], 0)
        n = torch.logsumexp(logits[len(self.yes_ids):], 0)
        p_yes = float(torch.sigmoid(y - n))
        return {"answer": "yes" if p_yes >= 0.5 else "no", "p_yes": round(p_yes, 3)}


def _load_images(paths: list[str]):
    from PIL import Image
    out = []
    for p in paths:
        try:
            out.append(Image.open(p).convert("RGB"))
        except Exception:
            pass
    return out


def run_job(job: dict, out_path: Path) -> dict:
    t0 = time.time()
    vlm = _LocalVLM(Path(job["wgp_root"]), device=job.get("device"), model_name=job.get("model"))
    results: list[dict] = []
    try:
        items = job.get("items") or []
        for idx, item in enumerate(items, 1):
            vlm._vis_cache.clear()
            frames = _load_images(item.get("frames") or [])
            pair_frames = [f.copy() if hasattr(f, "copy") else f for f in frames[:2]]
            for pf in pair_frames:
                if hasattr(pf, "thumbnail"):
                    pf.thumbnail((768, 432))
            frame_times = item.get("frame_times") or []
            checks = item.get("checks") or []
            print(f"[VLM {idx}/{len(items)}] {item.get('key')} ({len(frames)}f x {len(checks)}c)", flush=True)
            res_item = {"key": item.get("key"), "kind": item.get("kind"), "checks": []}
            for chk in checks:
                is_pair = chk.get("mode") == "pair" or chk.get("source") in ("anchor_pair", "boundary_pair")
                per_frame = [vlm.ask(pair_frames, chk["q"])] if is_pair else [vlm.ask([f], chk["q"]) for f in frames]
                if not per_frame:
                    continue
                p_mean = sum(r["p_yes"] for r in per_frame) / len(per_frame)
                worst = min(per_frame, key=lambda r: r["p_yes"]) if chk["expect"] == "yes" else max(per_frame, key=lambda r: r["p_yes"])
                w_idx = per_frame.index(worst)
                if chk["expect"] == "no":
                    if is_pair or len(per_frame) <= 3 or chk.get("source") == "quality":
                        # Pairs, short clips, and severe structural melt checks flag on worst sampled frame
                        p_eff = worst["p_yes"]
                    else:
                        # General negative-element checks across dense frames require multi-frame confirmation (avoids 1-frame 4B noise)
                        hits_no_fail = sum(1 for r in per_frame if r["p_yes"] >= 0.60)
                        need_neg_hits = max(2, math.ceil(len(per_frame) * 0.35))
                        p_eff = max(p_mean, worst["p_yes"]) if (hits_no_fail >= need_neg_hits or p_mean >= 0.50) else min(p_mean, 0.45)
                elif is_pair or len(per_frame) == 1:
                    p_eff = p_mean
                else:
                    hits = sum(1 for r in per_frame if r["p_yes"] >= 0.5)
                    need_hits = max(1, math.ceil(len(per_frame) * 0.6))
                    p_eff = p_mean if hits >= need_hits else min(p_mean, 0.45)
                ans = "yes" if p_eff >= 0.5 else "no"
                conf = round(max(p_eff, 1.0 - p_eff), 3)
                entry = {
                    **chk, "answer": ans, "p_yes": round(p_eff, 3), "mean_p_yes": round(p_mean, 3),
                    "worst_p_yes": worst["p_yes"], "confidence": conf, "frame_idx": w_idx,
                    "passed": ans == chk["expect"],
                }
                if 0 <= w_idx < len(frame_times):
                    entry["frame_ts"] = frame_times[w_idx]
                res_item["checks"].append(entry)
            results.append(res_item)
            out_path.write_text(json.dumps({"partial": True, "results": results}, indent=1), encoding="utf-8")
        payload = {"partial": False, "model": vlm.model_folder, "device": vlm.device, "elapsed": round(time.time() - t0, 1), "results": results}
        out_path.write_text(json.dumps(payload, indent=1), encoding="utf-8")
        return payload
    finally:
        vlm.close()


# ----------------------------------------------------------------------------------------------
# Host-side orchestration (runs in Studio / CLI process, spawns Wan2GP venv subprocess)
# ----------------------------------------------------------------------------------------------

def _import_critique():
    try:
        from pipeline import critique
        return critique
    except ImportError:
        from work.pipeline import critique
        return critique


def _import_critique_takes():
    try:
        from pipeline import critique_takes
        return critique_takes
    except ImportError:
        from work.pipeline import critique_takes
        return critique_takes


def sample_scene_frames_with_times(
    ffmpeg: Path,
    clip: Path,
    duration: float,
    issues: list[dict],
    out_dir: Path,
    max_frames: int = 24,
    chunk_bounds: list[tuple[str, float, float]] | None = None,
) -> tuple[list[str], list[float]]:
    """Extracts duration- and chunk-scaled representative frames, returning `(paths, timestamps_s)`."""
    ct = _import_critique_takes()
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = ct.compute_scaled_sample_timestamps(
        duration, chunk_bounds=chunk_bounds, issues=issues, min_frames=min(6, max_frames), max_frames=max_frames,
    )
    paths: list[str] = []
    out_ts: list[float] = []
    for idx, t in enumerate(ts):
        dst = out_dir / f"{clip.stem}_f{idx}.jpg"
        if ct.extract_video_frame(ffmpeg, clip, t, dst):
            paths.append(str(dst))
            out_ts.append(t)
    return paths, out_ts


def sample_scene_frames(
    ffmpeg: Path,
    clip: Path,
    duration: float,
    issues: list[dict],
    out_dir: Path,
    max_frames: int = 24,
    chunk_bounds: list[tuple[str, float, float]] | None = None,
) -> list[str]:
    """Extracts duration- and chunk-scaled representative frames from `clip`."""
    paths, _ = sample_scene_frames_with_times(ffmpeg, clip, duration, issues, out_dir, max_frames=max_frames, chunk_bounds=chunk_bounds)
    return paths


def build_vlm_job(
    ctx: Any,
    wgp_root: Path,
    scene_ids: list[str] | None = None,
    anchors: bool = False,
    anchor_ids: list[str] | None = None,
    model: str | None = None,
    frame_dir: Path | None = None,
    force: bool = False,
    take_ids: dict[str, str] | None = None,
) -> tuple[dict, dict[str, dict]]:
    """Builds a VLM QA job dict plus metadata map, targeting explicit `take_ids` when supplied."""
    critique = _import_critique()
    ct = _import_critique_takes()
    raw_cfg = getattr(ctx, "raw", None) or getattr(ctx, "cfg", None) or {}
    chars = getattr(ctx, "characters", None) or raw_cfg.get("characters") or {}
    scenes_src = getattr(ctx, "scenes", None) if getattr(ctx, "scenes", None) is not None else raw_cfg.get("scenes")
    anchors_src = getattr(ctx, "anchors", None) if getattr(ctx, "anchors", None) is not None else raw_cfg.get("anchors")
    items: list[dict] = []
    meta: dict[str, dict] = {}
    smap = {s["id"]: s for s in (scenes_src or []) if isinstance(s, dict) and s.get("id")}
    amap = {critique.anchor_id_from_cfg(a): a for a in (anchors_src or []) if isinstance(a, dict) and critique.anchor_id_from_cfg(a)}
    req_sids = list(scene_ids) if scene_ids else ([] if anchors else list(smap.keys()))
    fdir = frame_dir or (critique.critique_dir(ctx) / "_vlm_frames")
    fps = float(getattr(ctx, "fps", 24) or 24)
    for sid in req_sids:
        sc = smap.get(sid)
        if not sc:
            continue
        req_tid = (take_ids or {}).get(sid)
        t0 = critique.critique_scene(ctx, sid, sheet=True, take_id=req_tid)
        if t0.get("error"):
            continue
        t1 = t0.get("tier1") or {}
        if not force and t1 and (not t1.get("take_key") or critique.same_take_key(t1.get("take_key"), t0.get("take_key"))):
            continue
        checks = build_scene_checklist(sc, chars)
        if not checks:
            meta.setdefault("_empty_scenes", []).append({"sid": sid, "take_id": req_tid or ct.take_id_from_key(t0.get("take_key")), "take_key": t0.get("take_key") or ""})
            continue
        clip, _, _ = critique.resolve_scene_clip(ctx, sc, take_id=req_tid)
        if not clip:
            continue
        dur = float(sc.get("duration") or max(0.5, float(sc.get("end", 0)) - float(sc.get("start", 0)) or 3.0))
        c_bounds = ct.load_scene_chunk_bounds_sec(ctx, sc, fps=fps)
        frames, frame_times = sample_scene_frames_with_times(
            ctx.ffmpeg, clip, dur, (t0.get("tier0") or {}).get("issues") or [], fdir, chunk_bounds=c_bounds,
        )
        if not frames:
            continue
        items.append({"key": sid, "kind": "scene", "frames": frames, "frame_times": frame_times, "checks": checks})
        meta[sid] = {
            "kind": "scene", "take_key": t0.get("take_key") or "", "take_id": req_tid or ct.take_id_from_key(t0.get("take_key")),
            "frame_dir": str(fdir),
        }
        # Side-by-side anchor continuity checks at scene start / actual end boundaries
        clip_dur = float((t0.get("tier0") or {}).get("metrics", {}).get("duration") or dur)
        for b_tag, a_raw, t_sample in (
            ("bstart", sc.get("anchor_id") or sc.get("anchor"), 0.04),
            ("bend", sc.get("anchor_end"), max(0.05, clip_dur - 0.05)),
        ):
            aid = critique.anchor_id_from_cfg(a_raw)
            acfg = amap.get(aid) if aid else None
            ap = critique.resolve_anchor_file(ctx, aid, acfg) if aid else None
            if not ap:
                continue
            q_txt = (
                "Do both images depict the same character/clothing and location setting continuously?"
                if _anchor_has_character(acfg, chars)
                else "Do both images depict the same location, architecture, and setting continuously?"
            )
            bframe = ct.extract_video_frame(ctx.ffmpeg, clip, t_sample, fdir / f"{clip.stem}_{b_tag}.jpg")
            if bframe:
                bkey = f"{b_tag}:{sid}"
                items.append({"key": bkey, "kind": "boundary_pair", "frames": [str(ap), str(bframe)], "checks": [{"q": q_txt, "expect": "yes", "source": "boundary_pair", "mode": "pair"}]})
                meta[bkey] = {"kind": "boundary_pair", "scene_id": sid, "take_key": t0.get("take_key") or "", "take_id": meta[sid]["take_id"], "anchor_id": aid, "tag": b_tag}

    if anchors or anchor_ids:
        critique.critique_anchors(ctx, anchor_ids=anchor_ids)
        req_aids = list(anchor_ids) if anchor_ids else list(amap.keys())
        for aid in req_aids:
            acfg = amap.get(aid)
            if not acfg:
                continue
            ap = critique.resolve_anchor_file(ctx, aid, acfg)
            checks = build_anchor_checklist(acfg, chars)
            if ap and checks:
                key = f"anchor:{aid}"
                items.append({"key": key, "kind": "anchor", "frames": [str(ap)], "checks": checks})
                meta[key] = {"kind": "anchor", "id": aid, "file": ap.name}
        seen_pairs: set[tuple[str, str]] = set()
        for sc in smap.values():
            a1 = critique.anchor_id_from_cfg(sc.get("anchor_id") or sc.get("anchor"))
            a2 = critique.anchor_id_from_cfg(sc.get("anchor_end"))
            if not a1 or not a2 or a1 == a2 or (a1, a2) in seen_pairs:
                continue
            if anchor_ids and a1 not in anchor_ids and a2 not in anchor_ids:
                continue
            p1, p2 = critique.resolve_anchor_file(ctx, a1, amap.get(a1)), critique.resolve_anchor_file(ctx, a2, amap.get(a2))
            if p1 and p2:
                seen_pairs.add((a1, a2))
                key = f"pair:{a1}:{a2}"
                items.append({"key": key, "kind": "anchor_pair", "frames": [str(p1), str(p2)], "checks": build_pair_checks()})
                meta[key] = {"kind": "anchor_pair", "scene_id": sc["id"], "a1": a1, "a2": a2}

    job = {"wgp_root": str(wgp_root), "device": "cuda", "model": model, "items": items}
    return job, meta


def apply_vlm_results(ctx: Any, payload: dict, meta: dict[str, dict]) -> dict:
    """Merges Tier 1 VLM check results into per-take scene critique JSONs and anchors.json."""
    critique = _import_critique()
    ct = _import_critique_takes()
    cdir = critique.critique_dir(ctx)
    anchors_path = cdir / "anchors.json"
    anchors_doc = json.loads(anchors_path.read_text(encoding="utf-8")) if anchors_path.is_file() else {"version": 1, "anchors": {}, "pairs": {}}
    updated_scenes: list[str] = []
    now_ts = round(time.time(), 3)
    scene_checks_map: dict[str, dict] = {}
    for res in payload.get("results") or []:
        key = str(res.get("key") or "")
        info = meta.get(key) or {"kind": res.get("kind")}
        kind = info.get("kind")
        if kind == "scene":
            sc_bucket = scene_checks_map.setdefault(key, {"info": info, "checks": []})
            sc_bucket["info"] = info
            sc_bucket["checks"] = list(res.get("checks") or []) + sc_bucket["checks"]
        elif kind == "boundary_pair":
            psid = str(info.get("scene_id") or "")
            if psid:
                sc_bucket = scene_checks_map.setdefault(psid, {"info": {"take_key": info.get("take_key") or "", "take_id": info.get("take_id") or ""}, "checks": []})
                for bc in res.get("checks") or []:
                    sc_bucket["checks"].append({**bc, "q": f"[{info.get('tag', 'boundary')} {info.get('anchor_id', '')}] {bc.get('q', '')}"})
        elif kind == "anchor":
            aid = info.get("id") or key.split(":", 1)[-1]
            cur_a = anchors_doc.setdefault("anchors", {}).get(aid) or {"id": aid}
            cur_a["tier1"] = {"model": payload.get("model"), "checked_at": now_ts, "checks": res.get("checks") or []}
            anchors_doc["anchors"][aid] = cur_a
        elif kind == "anchor_pair":
            anchors_doc.setdefault("pairs", {})[key] = {**info, "model": payload.get("model"), "checked_at": now_ts, "checks": res.get("checks") or []}
    for psid, sdata in scene_checks_map.items():
        info = sdata["info"]
        cur = critique.load_scene_critique(ctx, psid) or {"version": 1, "scene_id": psid}
        tkey = info.get("take_key") or cur.get("take_key") or ""
        t1_pay = {"model": payload.get("model"), "device": payload.get("device"), "elapsed": payload.get("elapsed"), "checked_at": now_ts, "take_key": tkey, "checks": sdata["checks"]}
        merged = ct.apply_tier1_to_doc(
            cur, sid=psid, target_take_id=info.get("take_id"), target_take_key=tkey,
            tier1_payload=t1_pay, same_key_fn=critique.same_take_key,
        )
        critique.save_scene_critique(ctx, psid, merged)
        updated_scenes.append(psid)
    for empty_item in meta.get("_empty_scenes") or []:
        esid = empty_item["sid"] if isinstance(empty_item, dict) else str(empty_item)
        etid = empty_item.get("take_id") if isinstance(empty_item, dict) else None
        ekey = empty_item.get("take_key") if isinstance(empty_item, dict) else ""
        cur = critique.load_scene_critique(ctx, esid)
        if cur:
            tkey = ekey or cur.get("take_key") or ""
            t1_pay = {"model": payload.get("model"), "checked_at": now_ts, "take_key": tkey, "checks": []}
            merged = ct.apply_tier1_to_doc(
                cur, sid=esid, target_take_id=etid, target_take_key=tkey,
                tier1_payload=t1_pay, same_key_fn=critique.same_take_key,
            )
            critique.save_scene_critique(ctx, esid, merged)
            if esid not in updated_scenes:
                updated_scenes.append(esid)
    if payload.get("results"):
        anchors_doc["updated_at"] = round(time.time(), 3)
        anchors_path.parent.mkdir(parents=True, exist_ok=True)
        anchors_path.write_text(json.dumps(anchors_doc, indent=2), encoding="utf-8")
    return {"updated_scenes": updated_scenes, "anchors_file": str(anchors_path), "model": payload.get("model"), "elapsed": payload.get("elapsed"), "results": payload.get("results") or []}


def run_vlm_critique(
    ctx: Any,
    scene_ids: list[str] | None = None,
    anchors: bool = False,
    anchor_ids: list[str] | None = None,
    model: str | None = None,
    force: bool = False,
    timeout: int = 900,
    take_ids: dict[str, str] | None = None,
) -> dict:
    """Runs Tier 1 Qwen3-VL QA inside Wan2GP venv and merges results into cached critique files."""
    wgp_root = find_wgp_root(ctx)
    wgp_py = find_wgp_python(wgp_root)
    if not wgp_root or not wgp_py:
        raise RuntimeError("Wan2GP Python venv or ckpts directory not found; Tier 1 VLM unavailable.")
    with tempfile.TemporaryDirectory(prefix="mvg_vlm_") as td:
        tmp = Path(td)
        job, meta = build_vlm_job(
            ctx, wgp_root, scene_ids=scene_ids, anchors=anchors, anchor_ids=anchor_ids,
            model=model, frame_dir=tmp / "frames", force=force, take_ids=take_ids,
        )
        if not job["items"]:
            if meta.get("_empty_scenes"):
                return apply_vlm_results(ctx, {"model": None, "results": []}, meta)
            return {"updated_scenes": [], "results": [], "skipped": "no VLM checklist items matched"}
        job_p, out_p = tmp / "job.json", tmp / "out.json"
        job_p.write_text(json.dumps(job, indent=1), encoding="utf-8")
        proc = subprocess.run([str(wgp_py), str(Path(__file__).resolve()), "--job", str(job_p), "--out", str(out_p)],
                              capture_output=True, text=True, timeout=timeout)
        if proc.returncode != 0 or not out_p.is_file():
            raise RuntimeError(f"VLM runner failed (rc={proc.returncode}): {(proc.stderr or proc.stdout)[-400:]}")
        payload = json.loads(out_p.read_text(encoding="utf-8"))
        return apply_vlm_results(ctx, payload, meta)


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Local Qwen3-VL checklist QA (runs inside Wan2GP venv)")
    ap.add_argument("--job", required=True)
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    job = json.loads(Path(a.job).read_text(encoding="utf-8"))
    run_job(job, Path(a.out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
