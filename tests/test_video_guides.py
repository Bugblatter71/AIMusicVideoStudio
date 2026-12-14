"""Unit tests for scene/chunk Ref2VA reference_video, GV control_video, and opt-in use_end_anchor."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from work.pipeline.context import ProjectContext
from work.pipeline.seam_pipeline import compute_chunk_render_hash
from work.pipeline.stage2_hashes import compute_project_task_hashes
from work.pipeline.video_guides import (
    apply_video_guide_to_task,
    resolve_scene_video_guide,
    supports_end_anchor_for_task,
    video_guide_hash_payload,
)


class TestVideoGuides(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.proj = Path(self.tmp.name) / "demo"
        (self.proj / "work" / "anchors").mkdir(parents=True)
        (self.proj / "references").mkdir(parents=True)
        (self.proj / "audio").mkdir(parents=True)
        self.a1 = self.proj / "work" / "anchors" / "A01_Start.jpg"
        self.a2 = self.proj / "work" / "anchors" / "A02_End.jpg"
        self.a1.write_bytes(b"jpg-start-1")
        self.a2.write_bytes(b"jpg-end-2")
        self.ref_vid = self.proj / "references" / "ref.mp4"
        self.ref_vid.write_bytes(b"mp4-ref-v1")
        self.ctrl_vid = self.proj / "references" / "ctrl.mp4"
        self.ctrl_vid.write_bytes(b"mp4-ctrl-v1")
        self.mask_vid = self.proj / "references" / "mask.mp4"
        self.mask_vid.write_bytes(b"mp4-mask-v1")
        self.tail_vid = self.proj / "references" / "tail.mp4"
        self.tail_vid.write_bytes(b"mp4-tail-18f")
        self.wav = self.proj / "audio" / "lead.wav"
        self.wav.write_bytes(b"RIFF0000WAVE")

        self.fl2va_spec = {"model_type": "minimax_h3_fl2va_pruned_pdd", "audio_prompt_type": "A", "image_prompt_type": "S"}
        self.ref2va_spec = {"model_type": "minimax_h3_ref2va_pruned_ptd_refasymopd", "audio_prompt_type": "AS", "image_prompt_type": "S"}

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_ctx(self, scenes: list[dict]) -> ProjectContext:
        cfg_path = self.proj / "demo.json"
        cfg = {
            "project_name": "demo",
            "audio": {"stems": {"lead": "audio/lead.wav"}},
            "render_settings": {
                "resolution": "1280x720",
                "video_renderer": 9,
                "video_shared": {"num_inference_steps": 8, "audio_prompt_type": "AS"},
            },
            "scenes": scenes,
        }
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        return ProjectContext(cfg_path)

    def test_supports_end_anchor_opt_in_and_precedence(self) -> None:
        self.assertTrue(supports_end_anchor_for_task(self.fl2va_spec, {}))
        self.assertFalse(supports_end_anchor_for_task(self.ref2va_spec, {}))
        self.assertTrue(supports_end_anchor_for_task(self.ref2va_spec, {"use_end_anchor": True}))
        self.assertFalse(supports_end_anchor_for_task(self.ref2va_spec, {"use_end_anchor": True}, {"use_end_anchor": False}))
        self.assertTrue(supports_end_anchor_for_task(self.ref2va_spec, {}, {"use_end_anchor": True}))

    def test_untouched_scene_produces_empty_hash_payload(self) -> None:
        self.assertEqual(video_guide_hash_payload(self.proj, self.ref2va_spec, {"id": "S01"}), {})
        self.assertEqual(video_guide_hash_payload(self.proj, self.fl2va_spec, {"id": "S01"}), {})

    def test_reference_video_ref2va_only_and_vpt_merge(self) -> None:
        sc = {"id": "S18", "reference_video": "references/ref.mp4"}
        self.assertIsNone(resolve_scene_video_guide(self.proj, self.fl2va_spec, sc))
        info = resolve_scene_video_guide(self.proj, self.ref2va_spec, sc)
        self.assertIsNotNone(info)
        self.assertEqual(info["mode"], "reference")
        self.assertEqual(info["video_prompt_type"], "V-U")

        task = {"video_prompt_type": "I"}
        apply_video_guide_to_task(task, self.proj, self.ref2va_spec, sc)
        self.assertEqual(task["video_guide"], str(self.ref_vid))
        self.assertEqual(task["video_prompt_type"], "V-UI")

        duet_task = {"video_guide": "already_set.mp4", "video_prompt_type": "GVA"}
        apply_video_guide_to_task(duet_task, self.proj, self.ref2va_spec, sc)
        self.assertEqual(duet_task["video_guide"], "already_set.mp4")

    def test_control_video_and_mask_resolution(self) -> None:
        sc = {"id": "S19", "control_video": "references/ctrl.mp4", "denoising_strength": 0.58}
        task = {"video_prompt_type": ""}
        apply_video_guide_to_task(task, self.proj, self.fl2va_spec, sc)
        self.assertEqual(task["video_guide"], str(self.ctrl_vid))
        self.assertEqual(task["video_prompt_type"], "GV")
        self.assertAlmostEqual(task["denoising_strength"], 0.58)
        self.assertNotIn("video_mask", task)

        ch = {"id": "c02", "control_mask": "references/mask.mp4", "masking_strength": 0.85}
        task2 = {"video_prompt_type": ""}
        apply_video_guide_to_task(task2, self.proj, self.fl2va_spec, sc, ch)
        self.assertEqual(task2["video_prompt_type"], "GVA")
        self.assertEqual(task2["video_mask"], str(self.mask_vid))
        self.assertAlmostEqual(task2["masking_strength"], 0.85)

    def test_make_video_task_continuation_with_ref_video_and_end_anchor(self) -> None:
        sc = {
            "id": "S19", "start": 0.0, "end": 10.0, "mode": "solo", "stem": "lead",
            "anchor": "A01_Start.jpg", "anchor_end": "A02_End.jpg", "image_refs": [],
            "prompt": "subject_definitions:\n<Subject 1> from <Picture 1>.\ndetailed_description:\nMotion from <Video 1> morphing to <Picture 2>.",
        }
        ch = {
            "id": "c03", "start_offset": 5.0, "end_offset": 10.0,
            "anchor_end": "A02_End.jpg", "use_end_anchor": True,
            "reference_video": "references/ref.mp4",
        }
        ctx = self._make_ctx([sc])
        task = ctx.make_video_task(
            output_filename="S19_solo_1280x720__c03",
            prompt=sc["prompt"],
            video_length=125,
            seed=42,
            image_start=self.a1,
            audio_path=self.wav,
            rspec=self.ref2va_spec,
            image_end=self.a2,
            sc=sc,
            ch=ch,
            video_source=self.tail_vid,
            overlap_frames=18,
        )
        self.assertEqual(task["image_prompt_type"], "VE")
        self.assertEqual(task["video_prompt_type"], "V-U")
        self.assertEqual(task["video_guide"], str(self.ref_vid))
        self.assertEqual(task["video_source"], str(self.tail_vid))
        self.assertEqual(task["image_end"], str(self.a2))
        self.assertNotIn("image_start", task)
        self.assertIn("<Video 1>", task["prompt"])
        self.assertIn("<Picture 2>", task["prompt"])

    def test_scene_and_chunk_hash_invalidation(self) -> None:
        base_ch = {"id": "c01", "start_offset": 0.0, "end_offset": 5.0, "prompt": "Test", "seed": 11}
        sc = {
            "id": "S18", "renderer": 9, "start": 0.0, "end": 5.0, "mode": "solo", "stem": "lead",
            "anchor": "A01_Start.jpg", "anchor_end": "A02_End.jpg", "image_refs": [],
            "prompt": "Base", "chunks": [dict(base_ch)],
        }
        ctx = self._make_ctx([sc])
        sc = ctx.scenes[0]
        h_map0 = compute_project_task_hashes(ctx)
        s18_key = next(k for k in h_map0 if k.startswith("S18_solo_"))
        h_plain = h_map0[s18_key][0]
        c_plain = compute_chunk_render_hash(
            ctx, sc, sc["chunks"][0], self.ref2va_spec, "1280x720", self.ref2va_spec["model_type"],
            "Test", "Test", 11, [], self.a1, self.a2, 125, 125, 0, "anchor:abc",
            "lead", "", 0.0, 5.0, "local",
        )

        sc["chunks"][0]["reference_video"] = "references/ref.mp4"
        h_ref1 = compute_project_task_hashes(ctx)[s18_key][0]
        c_ref1 = compute_chunk_render_hash(
            ctx, sc, sc["chunks"][0], self.ref2va_spec, "1280x720", self.ref2va_spec["model_type"],
            "Test", "Test", 11, [], self.a1, self.a2, 125, 125, 0, "anchor:abc",
            "lead", "", 0.0, 5.0, "local",
        )
        self.assertNotEqual(h_plain, h_ref1)
        self.assertNotEqual(c_plain, c_ref1)

        self.ref_vid.write_bytes(b"mp4-ref-v2-changed")
        h_ref2 = compute_project_task_hashes(ctx)[s18_key][0]
        c_ref2 = compute_chunk_render_hash(
            ctx, sc, sc["chunks"][0], self.ref2va_spec, "1280x720", self.ref2va_spec["model_type"],
            "Test", "Test", 11, [], self.a1, self.a2, 125, 125, 0, "anchor:abc",
            "lead", "", 0.0, 5.0, "local",
        )
        self.assertNotEqual(h_ref1, h_ref2)
        self.assertNotEqual(c_ref1, c_ref2)

        sc["chunks"][0]["use_end_anchor"] = True
        h_end = compute_project_task_hashes(ctx)[s18_key][0]
        c_end = compute_chunk_render_hash(
            ctx, sc, sc["chunks"][0], self.ref2va_spec, "1280x720", self.ref2va_spec["model_type"],
            "Test", "Test", 11, [], self.a1, self.a2, 125, 125, 0, "anchor:abc",
            "lead", "", 0.0, 5.0, "local",
        )
        self.assertNotEqual(h_ref2, h_end)
        self.assertNotEqual(c_ref2, c_end)


if __name__ == "__main__":
    unittest.main()
