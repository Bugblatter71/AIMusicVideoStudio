"""Offline unit & integration tests for Tier 1 Seamless Clip Chaining (H3 + LTX-2 + Wan 2.2)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import unittest
import wave
from pathlib import Path
from unittest import mock

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
WORK_DIR = WORKSPACE_ROOT / "work"
for p in (WORK_DIR, WORK_DIR / "ui"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from pipeline.context import ProjectContext
from pipeline.media_utils import probe_video_frames, resolve_ffmpeg_path
from pipeline.seam_normalize import (
    compute_color_match_params,
    decode_clip_frames_ppm,
    extract_lossless_tail,
    measure_laplacian_texture_energy,
    normalize_chunk_against_predecessor,
    strip_overlap_with_pin,
)
from pipeline.seamless_chain import (
    build_subdivided_chunks,
    prepare_inter_scene_task_args,
    resolve_overlap_frames,
    restitch_scene_chunks,
    supports_video_continuation,
)
from pipeline.stage2_hashes import compute_project_task_hashes
from pipeline.stage2_scenes import run_stage2_scenes
from pipeline.stage3_master import run_stage3_assemble_master
from pipeline.takes import load_takes_manifest
from pipeline.wgp_bridge import LazyWgpSession
import server
import server_chain
from server_engine_io import pick_next_eligible_item


def _write_wav(path: Path, dur_s: float = 22.0, sr: int = 16000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(b"\x01\x00" * int(dur_s * sr))


def _make_jpg(ffmpeg: Path, path: Path, color: str = "navy", size: str = "320x180") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [str(ffmpeg), "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c={color}:s={size}:d=0.1", "-vframes", "1", "-q:v", "2", str(path)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _mean_rgb(frame_tuple: tuple[int, int, bytes]) -> tuple[float, float, float]:
    _w, _h, raw = frame_tuple
    step = max(3, (len(raw) // 3 // 600) * 3)
    rs, gs, bs, n = 0, 0, 0, 0
    for i in range(0, len(raw) - 2, step):
        rs += raw[i]
        gs += raw[i + 1]
        bs += raw[i + 2]
        n += 1
    n = max(1, n)
    return rs / n, gs / n, bs / n


class TestSeamlessChaining(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ffmpeg = resolve_ffmpeg_path(WORKSPACE_ROOT, "", None)
        assert cls.ffmpeg and cls.ffmpeg.exists(), "tools/ffmpeg.exe is required for chaining tests"

    def _build_proj(self, root: Path, slug: str = "chain_proj") -> tuple[Path, Path]:
        pdir = root / slug
        pdir.mkdir(parents=True, exist_ok=True)
        _write_wav(pdir / "audio" / "master.wav", dur_s=24.0)
        _write_wav(pdir / "audio" / "male.wav", dur_s=24.0)
        _make_jpg(self.ffmpeg, pdir / "work" / "anchors" / "A01_start.jpg", color="steelblue")
        _make_jpg(self.ffmpeg, pdir / "work" / "anchors" / "A02_end.jpg", color="teal")
        profiles_dst = pdir / "model_profiles.json"
        profiles_dst.write_text((WORKSPACE_ROOT / "model_profiles.json").read_text(encoding="utf-8"), encoding="utf-8")

        cfg = {
            "project": {
                "name": "Chain Test",
                "master_audio": "audio/master.wav",
                "stems": {"male": "audio/male.wav"},
                "master_output": f"{slug}_Master.mp4",
                "master_resolution": "832x480",
                "fps": 24,
                "total_duration": 20.0,
                "fade_out_last_scene_seconds": 0,
            },
            "profiles_file": "model_profiles.json",
            "models": {
                "default_anchor_renderer": 1,
                "default_video_renderer": 1,
                "default_video_resolution": 1,
            },
            "anchors": [
                {"id": "A01", "filename": "A01_start.jpg", "seed": 11, "prompt": "Start frame"},
                {"id": "A02", "filename": "A02_end.jpg", "seed": 12, "prompt": "End frame"},
            ],
            "scenes": [
                {"id": "S01", "start": 0.0, "end": 5.0, "mode": "solo", "stem": "male", "anchor": "A01_start.jpg", "renderer": 1, "prompt": "Scene one performance.", "seed": 101},
                {"id": "S02", "start": 5.0, "end": 10.0, "mode": "solo", "stem": "male", "anchor": "A01_start.jpg", "renderer": 1, "continue_from": "prev", "prompt": "Scene two seamless continuation.", "seed": 202},
            ],
        }
        cfg_path = pdir / f"{slug}.json"
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        return pdir, cfg_path

    def test_01_overlap_grid_and_capability_guards(self):
        profiles = json.loads((WORKSPACE_ROOT / "model_profiles.json").read_text(encoding="utf-8"))
        vr = profiles["video_renderers"]
        self.assertEqual(resolve_overlap_frames(vr["1"], None), 18)
        self.assertEqual(resolve_overlap_frames(vr["1"], {"overlap_frames": 35}), 35)
        self.assertEqual(resolve_overlap_frames(vr["14"], None), 9)
        self.assertEqual(resolve_overlap_frames(vr["20"], {"overlap_frames": 17}), 17)
        self.assertEqual(resolve_overlap_frames(vr["17"], None), 9)

        self.assertTrue(supports_video_continuation(vr["1"], {"mode": "solo"}, "local")[0])
        self.assertTrue(supports_video_continuation(vr["9"], {"mode": "solo"}, "local")[0])
        self.assertTrue(supports_video_continuation(vr["14"], {"mode": "solo"}, "local")[0])
        self.assertTrue(supports_video_continuation(vr["20"], {"mode": "solo"}, "local")[0])
        self.assertTrue(supports_video_continuation(vr["17"], {"mode": "solo"}, "local")[0])

        self.assertFalse(supports_video_continuation(vr["19"], {"mode": "solo"}, "local")[0])
        self.assertFalse(supports_video_continuation(vr["1"], {"mode": "duet_method_b"}, "local")[0])
        self.assertFalse(supports_video_continuation(vr["1"], {"mode": "solo"}, "fal")[0])
        self.assertFalse(supports_video_continuation(vr["1"], {"mode": "solo"}, "minimax")[0])

    def test_02_lossless_tail_and_refresh_pin(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            clip_a = tdir / "clip_a.mp4"
            # Generate 48 frames (2.0s @ 24fps) with moving color/timecode box so each frame is distinct
            subprocess.run(
                [
                    str(self.ffmpeg), "-y", "-v", "error", "-f", "lavfi",
                    "-i", "testsrc2=size=320x180:rate=24:duration=2.0",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(clip_a),
                ],
                check=True,
            )
            tail = tdir / "tail_18.mp4"
            res = extract_lossless_tail(self.ffmpeg, clip_a, 18, tail)
            self.assertIsNotNone(res)
            self.assertEqual(probe_video_frames(self.ffmpeg, tail), 18)

            # Build raw continuation output: [18 frames from tail] + [1 extra copy of tail's last frame] + [24 fresh navy frames]
            # Refresh-pin should align boundary at frame index 18 (the 19th frame) and strip 19 frames!
            extra_f = tdir / "extra_f.mp4"
            extract_lossless_tail(self.ffmpeg, tail, 1, extra_f)
            fresh = tdir / "fresh.mp4"
            subprocess.run(
                [
                    str(self.ffmpeg), "-y", "-v", "error", "-f", "lavfi",
                    "-i", "color=c=navy:s=320x180:r=24:d=1.0",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(fresh),
                ],
                check=True,
            )
            raw_cont = tdir / "raw_cont.mp4"
            clist = tdir / "c.txt"
            clist.write_text("\n".join(f"file '{p.as_posix()}'" for p in (tail, extra_f, fresh)), encoding="utf-8")
            subprocess.run(
                [str(self.ffmpeg), "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(clist), "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(raw_cont)],
                check=True,
            )

            stripped = tdir / "stripped.mp4"
            _, stripped_n = strip_overlap_with_pin(self.ffmpeg, raw_cont, 18, stripped, ref_tail_clip=tail)
            self.assertEqual(stripped_n, 19)
            self.assertEqual(probe_video_frames(self.ffmpeg, stripped), 24)

    def test_03_color_transfer_and_texture_clamp(self):
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            clip_a = tdir / "a.mp4"
            clip_b = tdir / "b_shifted_sharp.mp4"
            norm_b = tdir / "b_norm.mp4"

            # Clip A: smooth midtone blue-slate checkerboard
            subprocess.run(
                [
                    str(self.ffmpeg), "-y", "-v", "error", "-f", "lavfi",
                    "-i", "color=c=#586c82:s=320x180:r=24:d=0.5",
                    "-vf", "drawbox=x=80:y=40:w=160:h=100:color=#70849a@1:t=fill",
                    "-c:v", "libx264", "-preset", "fast", "-crf", "12", "-pix_fmt", "yuv420p", str(clip_a),
                ],
                check=True,
            )
            # Clip B: noticeably warmer/brighter color shift + high-frequency grain & unsharp
            subprocess.run(
                [
                    str(self.ffmpeg), "-y", "-v", "error", "-f", "lavfi",
                    "-i", "color=c=#987654:s=320x180:r=24:d=0.5",
                    "-vf", "drawbox=x=80:y=40:w=160:h=100:color=#b89670@1:t=fill,noise=alls=14:allf=u,unsharp=5:5:1.8",
                    "-c:v", "libx264", "-preset", "fast", "-crf", "12", "-pix_fmt", "yuv420p", str(clip_b),
                ],
                check=True,
            )

            e_a = measure_laplacian_texture_energy(self.ffmpeg, clip_a)
            e_b = measure_laplacian_texture_energy(self.ffmpeg, clip_b)
            self.assertGreater(e_b, e_a * 1.2)

            frm_a = decode_clip_frames_ppm(self.ffmpeg, clip_a, 0, 0)[0]
            frm_b_before = decode_clip_frames_ppm(self.ffmpeg, clip_b, 0, 0)[0]
            normalize_chunk_against_predecessor(
                self.ffmpeg,
                clip_b,
                norm_b,
                prev_final_clip=clip_a,
                baseline_texture_energy=max(0.05, e_a),
                seam_settings={"color_match": True, "color_match_strength": 1.0, "texture_clamp": True, "texture_clamp_strength": 0.85},
            )
            frm_b_after = decode_clip_frames_ppm(self.ffmpeg, norm_b, 0, 0)[0]
            mu_a = _mean_rgb(frm_a)
            mu_before = _mean_rgb(frm_b_before)
            mu_after = _mean_rgb(frm_b_after)
            err_before = sum(abs(x - y) for x, y in zip(mu_a, mu_before))
            err_after = sum(abs(x - y) for x, y in zip(mu_a, mu_after))
            self.assertLess(err_after, err_before * 0.45, f"Expected significant color alignment: {mu_a} vs before={mu_before} after={mu_after}")

            e_after = measure_laplacian_texture_energy(self.ffmpeg, norm_b)
            self.assertLess(e_after, e_b, f"Expected Laplacian clamping to reduce excess sharpening: before={e_b} after={e_after}")

    def test_04_intra_scene_4x5s_chunks_incremental_reroll(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdir, cfg_path = self._build_proj(Path(tmp), slug="chunks_proj")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["scenes"] = [
                {
                    "id": "S01", "start": 0.0, "end": 20.0, "mode": "solo", "stem": "male",
                    "anchor": "A01_start.jpg", "renderer": 1, "prompt": "Base camera motion.", "seed": 500,
                }
            ]
            cfg["scenes"][0]["chunks"] = build_subdivided_chunks(cfg["scenes"][0], 4, by_duration=False)
            self.assertEqual(len(cfg["scenes"][0]["chunks"]), 4)
            cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

            ctx = ProjectContext(cfg_path)
            state = ctx.load_state_hashes()
            run_stage2_scenes(ctx, LazyWgpSession(ctx), state, ["ALL"], set(), dummy_render=True, no_stitch=True)

            cdir = ctx.renders_dir / "chunks" / "S01"
            stem = "S01_solo_832x480"
            c_mp4s = [cdir / f"{stem}__c{i:02d}.mp4" for i in range(1, 5)]
            for i, p in enumerate(c_mp4s, 1):
                self.assertTrue(p.is_file(), f"Missing chunk {i}: {p}")
                self.assertTrue((cdir / f"{stem}__c{i:02d}_tail.mp4").is_file())
                self.assertEqual(probe_video_frames(self.ffmpeg, p), 120, f"Chunk {i} must trim to exact 5.00s (120f)")
            out_mp4 = ctx.renders_dir / f"{stem}.mp4"
            self.assertTrue(out_mp4.is_file() and out_mp4.stat().st_size > 10000)
            self.assertEqual(probe_video_frames(self.ffmpeg, out_mp4), 480, "4x5s stitched scene must match exact 20.00s (480f)")

            mf = load_takes_manifest(pdir)
            self.assertEqual(len(mf["scenes"]["S01"]["takes"]), 1)
            cstate_txt = (cdir / "chunk_state.json").read_text(encoding="utf-8")
            self.assertNotIn(str(pdir).replace("\\", "/"), cstate_txt.replace("\\", "/"))

            mtimes_before = [p.stat().st_mtime_ns for p in c_mp4s]
            time.sleep(0.05)

            # Edit ONLY Chunk 3 prompt -> incremental re-render must skip c01 & c02 and re-render c03 & c04
            cfg2 = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg2["scenes"][0]["chunks"][2]["prompt"] = "Sudden close-up spin!"
            cfg_path.write_text(json.dumps(cfg2, indent=2), encoding="utf-8")

            ctx2 = ProjectContext(cfg_path)
            state2 = ctx2.load_state_hashes()
            run_stage2_scenes(ctx2, LazyWgpSession(ctx2), state2, [], set(), dummy_render=True, no_stitch=True)
            mtimes_after = [p.stat().st_mtime_ns for p in c_mp4s]
            self.assertEqual(mtimes_after[0], mtimes_before[0], "c01 should skip")
            self.assertEqual(mtimes_after[1], mtimes_before[1], "c02 should skip")
            self.assertGreater(mtimes_after[2], mtimes_before[2], "c03 should re-render")
            self.assertGreater(mtimes_after[3], mtimes_before[3], "c04 should cascade re-render")

    def test_05_inter_scene_continue_from_and_upstream_staleness(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdir, cfg_path = self._build_proj(Path(tmp), slug="inter_proj")
            ctx = ProjectContext(cfg_path)
            h_before = compute_project_task_hashes(ctx)

            # Queue dependency guard: S02 continues from S01, so pick_next_eligible_item must pick S01 while S01 is queued
            q_items = [
                {"idx": 1, "scene_id": "S02", "output_filename": "S02_solo_832x480", "status": "queued", "needs_render": True, "continue_from": "S01", "backend": "local"},
                {"idx": 2, "scene_id": "S01", "output_filename": "S01_solo_832x480", "status": "queued", "needs_render": True, "backend": "local"},
            ]
            _, picked = pick_next_eligible_item(q_items, "local", server)
            self.assertEqual(picked["scene_id"], "S01")

            # Render both S01 and S02 in dummy mode -> S01 tail must be cached and S02 uses video_source task args
            state = ctx.load_state_hashes()
            scene_meta = run_stage2_scenes(ctx, LazyWgpSession(ctx), state, ["ALL"], set(), dummy_render=True, no_stitch=True)
            self.assertTrue((ctx.renders_dir / "tails" / "S01_solo_832x480_ov18_tail.mp4").is_file())
            self.assertTrue((ctx.renders_dir / "S02_solo_832x480__raw_cont.mp4").is_file())
            self.assertEqual(
                state["scene_renders"]["S02_solo_832x480"]["frames"],
                probe_video_frames(self.ffmpeg, ctx.renders_dir / "S02_solo_832x480.mp4"),
            )

            # Verify prepare_inter_scene_task_args & make_video_task contract for S02
            vrspec = ctx.resolve_video_renderer(ctx.scenes[1])[1]
            default_wav = ctx.resolve_scene_audio("S02", "male", 5.0, 5.0, 124)
            vsrc, ov, eff_f, eff_wav, _ = prepare_inter_scene_task_args(ctx, ctx.scenes[1], vrspec, 5.0, 124, "male", "solo", default_wav)
            self.assertIsNotNone(vsrc)
            self.assertEqual(ov, 18)
            self.assertGreater(eff_f, 124)
            t2 = ctx.make_video_task(
                "S02_solo_832x480", ctx.scenes[1]["prompt"], eff_f, 202,
                pdir / "work" / "anchors" / "A01_start.jpg", eff_wav, vrspec,
                sc=ctx.scenes[1], video_source=vsrc, overlap_frames=ov,
            )
            self.assertEqual(t2["image_prompt_type"], "V")
            self.assertNotIn("image_start", t2)
            self.assertEqual(t2["sliding_window_overlap"], 18)
            self.assertIn("S01_solo_832x480_ov18_tail.mp4", t2["video_source"])

            # Hash of S02 changes now that S01 exists on disk (upstream_sig changed from missing to file hash)
            h_after = compute_project_task_hashes(ctx)
            self.assertNotEqual(h_before["S02_solo_832x480"][0], h_after["S02_solo_832x480"][0])

            # Stage 3 master assembly succeeds with seam normalization hook
            self.assertTrue(run_stage3_assemble_master(ctx, scene_meta))
            self.assertTrue(ctx.master_output.is_file())

    def test_06_chain_http_endpoints(self):
        class _FakeHandler:
            def __init__(self):
                self.status = 200
                self.payload = None
            def send_json(self, data, status=200):
                self.status = int(status)
                self.payload = data
            def send_error_json(self, message, status=400):
                self.status = int(status)
                self.payload = {"error": message}

        with tempfile.TemporaryDirectory() as tmp:
            pdir, cfg_path = self._build_proj(Path(tmp), slug="http_chain")
            req_proj = lambda h, s, slug: (pdir, cfg_path)

            h = _FakeHandler()
            with mock.patch.object(server, "compute_fast_project_queue", return_value=[]):
                # 1. Subdivide S01 (5s -> 2 chunks)
                ok = server_chain.handle_chain_post(h, server, "/api/project/http_chain/scene/S01/chunks/subdivide", {"count": 2}, req_proj)
                self.assertTrue(ok)
                self.assertEqual(h.status, 200)
                self.assertEqual(len(h.payload["chunks"]), 2)

                # 2. GET chunk status (including live rendering detection & queue chunk progress)
                eng_st = pdir / "work" / "jobs" / "engine_status_local__S01_solo_832x480.json"
                eng_st.parent.mkdir(parents=True, exist_ok=True)
                eng_st.write_text(json.dumps({
                    "state": "rendering", "backend": "local", "filename": "S01_solo_832x480.mp4",
                    "output_filename": "S01_solo_832x480", "reason": "MISSING FILE (TARGETED) (c01 1/2)",
                    "pct": 28.0, "step": 1, "total_steps": 8, "raw_phase": "Denoising",
                }), encoding="utf-8")
                ok_g = server_chain.handle_chain_get(h, server, "/api/project/http_chain/scene/S01/chunks", {}, req_proj)
                self.assertTrue(ok_g)
                self.assertTrue(h.payload["supported"])
                self.assertEqual(len(h.payload["chunks"]), 2)
                self.assertTrue(h.payload["chunks"][0]["rendering"])
                self.assertEqual(h.payload["chunks"][0]["pct"], 28.0)
                self.assertFalse(h.payload["chunks"][1]["rendering"])

                # 2b. Queue annotation + chunked scene ETA & remaining time accuracy
                from pipeline.media_utils import attach_queue_time_estimates, estimate_scene_render_time
                p_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                mono_sc = dict(p_cfg["scenes"][0], start=0.0, end=20.0)
                mono_sc.pop("chunks", None)
                est_m = estimate_scene_render_time(mono_sc, ctx=ProjectContext(cfg_path), resolution="1920x1088")
                p_cfg["scenes"][0]["start"], p_cfg["scenes"][0]["end"] = 0.0, 20.0
                p_cfg["scenes"][0]["chunks"] = build_subdivided_chunks(p_cfg["scenes"][0], 4, by_duration=False)
                est_c = estimate_scene_render_time(p_cfg["scenes"][0], ctx=ProjectContext(cfg_path), resolution="1920x1088")
                self.assertEqual(est_c["regime"], "chunked")
                self.assertEqual(est_c["chunk_count"], 4)
                self.assertEqual(len(est_c["chunk_estimates"]), 4)
                self.assertFalse(est_c["is_split_window"])
                self.assertLess(est_c["estimated_seconds"], est_m["estimated_seconds"])

                q_demo = [{"idx": 1, "scene_id": "S01", "filename": "S01_solo_832x480.mp4", "output_filename": "S01_solo_832x480", "status": "rendering", "reason": "MISSING FILE (TARGETED) (c01 1/4)", "resolution": "1920x1088", "started_at": time.time() - 600.0}]
                attach_queue_time_estimates(q_demo, {"S01": p_cfg["scenes"][0]}, ctx=ProjectContext(cfg_path), default_res="1920x1088", live_eng={"filename": "S01_solo_832x480.mp4", "started_at": time.time() - 600.0, "pct": 50.0, "step": 4, "reason": "MISSING FILE (TARGETED) (c01 1/4)"})
                self.assertEqual(q_demo[0]["regime"], "chunked")
                self.assertGreater(q_demo[0]["estimated_remaining_seconds"], sum(est_c["chunk_estimates"][1:]))
                server_chain.annotate_chain_queue_items(q_demo, {"S01": p_cfg["scenes"][0]}, ctx=ProjectContext(cfg_path))
                self.assertEqual(q_demo[0]["chunk_count"], 4)
                self.assertEqual(q_demo[0]["chunks_progress"][0]["status"], "rendering")
                self.assertEqual(q_demo[0]["chunks_progress"][0]["pct"], 28.0)
                q_done_no_chunks = [{"idx": 1, "scene_id": "S01", "filename": "S01_solo_832x480.mp4", "output_filename": "S01_solo_832x480", "status": "completed"}]
                server_chain.annotate_chain_queue_items(q_done_no_chunks, {"S01": p_cfg["scenes"][0]}, ctx=ProjectContext(cfg_path))
                self.assertNotIn("chunks_progress", q_done_no_chunks[0])
                self.assertNotIn("chunk_count", q_done_no_chunks[0])
                from ui import server_queue_history
                mf_p = pdir / "work" / "takes_manifest.json"
                mf_p.write_text(json.dumps({"scenes": {"S01": {"takes": [
                    {"take_id": "tk_mono", "take_number": 1, "out_name": "S01_solo_832x480", "created_at": 1000.0, "elapsed_s": 50.0, "scene_snapshot": {"id": "S01"}},
                    {"take_id": "tk_chunks", "take_number": 2, "out_name": "S01_solo_832x480", "created_at": 2000.0, "elapsed_s": 40.0, "scene_snapshot": {"id": "S01", "chunks": [{"id": "c01"}, {"id": "c02"}]}},
                ]}}}), encoding="utf-8")
                done_hist = server_queue_history.get_done_queue_history(server, pdir, [])
                by_tid = {d.get("take_id"): d for d in done_hist}
                self.assertNotIn("chunks_progress", by_tid["tk_mono"])
                self.assertNotIn("chunk_count", by_tid["tk_mono"])
                self.assertEqual(by_tid["tk_chunks"]["chunk_count"], 2)
                self.assertEqual([c["id"] for c in by_tid["tk_chunks"]["chunks_progress"]], ["c01", "c02"])
                eng_st.unlink(missing_ok=True)

                # 3. Clear chunks
                ok_c = server_chain.handle_chain_post(h, server, "/api/project/http_chain/scene/S01/chunks/clear", {}, req_proj)
                self.assertTrue(ok_c)
                self.assertEqual(h.payload["chunks"], [])

                # 4. /chunks/render returns 409 Conflict when local GPU is already busy
                with mock.patch.object(server, "local_adhoc_busy", True):
                    ok_r = server_chain.handle_chain_post(h, server, "/api/project/http_chain/scene/S01/chunks/render", {"from_chunk_id": "c02"}, req_proj)
                    self.assertTrue(ok_r)
                    self.assertEqual(h.status, 409)

                # 5. Scene split/delete cleanup keeps chunk offsets & continue_from clean
                from pipeline.scene_ops import delete_scene_in_project_data, split_scene_in_project_data
                p_data = json.loads(cfg_path.read_text(encoding="utf-8"))
                p_data["scenes"][0]["end"] = 10.0
                p_data["scenes"][0]["chunks"] = build_subdivided_chunks(p_data["scenes"][0], 2, by_duration=False)
                p_data["scenes"][1] = {"id": "S02", "start": 10.0, "end": 15.0, "mode": "solo", "continue_from": "S01"}
                p_data, s1, s2 = split_scene_in_project_data(p_data, "S01", 5.0)
                self.assertNotIn("chunks", s1)
                self.assertNotIn("chunks", s2)
                p_data2 = {
                    "scenes": [
                        {"id": "S01", "start": 0.0, "end": 5.0},
                        {"id": "S02", "start": 5.0, "end": 10.0, "continue_from": "S01"},
                    ]
                }
                delete_scene_in_project_data(p_data2, "S01")
                self.assertNotIn("continue_from", p_data2["scenes"][0])

    def test_07_object_kind_no_band_prompt_and_per_chunk_anchor_cut_and_end(self):
        """Object entities must not inject musician/instrument phrasing, and per-chunk anchor/anchor_end work cleanly."""
        from pipeline.characters import build_tag_lookup, compile_character_prompt
        from pipeline.seamless_chain import compute_scene_chain_hash_extras, render_scene_chunks

        with tempfile.TemporaryDirectory(prefix="mvg_obj_chunk_") as td:
            pdir = Path(td)
            (pdir / "references" / "tower").mkdir(parents=True, exist_ok=True)
            tower_ref = pdir / "references" / "tower" / "tower.jpg"
            _make_jpg(self.ffmpeg, tower_ref, color="gray")
            chars = {
                "centraltower": {
                    "id": "centraltower",
                    "name": "CentralTower",
                    "kind": "object",
                    "default_look": "default",
                    "physical_traits": "Central Tower",
                    "looks": {"default": {"tag": "@centraltower", "description": "", "image_refs": ["references/tower/tower.jpg"]}},
                },
                "band": {
                    "id": "band",
                    "name": "Orchestra",
                    "kind": "ensemble",
                    "default_look": "strings",
                    "physical_traits": "strings",
                    "looks": {"strings": {"tag": "@strings", "description": "chamber strings", "image_refs": ["references/tower/tower.jpg"]}},
                },
            }
            lookup = build_tag_lookup(chars, pdir)
            obj_p, obj_refs = compile_character_prompt("Camera glides toward @centraltower at night", lookup, supports_refs=True)
            self.assertEqual(len(obj_refs), 1)
            for forbidden in ("instrument", "group staging", "attire", "soundstage"):
                self.assertNotIn(forbidden, obj_p.lower())
            self.assertIn("Central Tower", obj_p)

            ens_p, _ = compile_character_prompt("Camera sweeps past @strings", lookup, supports_refs=True)
            self.assertIn("instrument details", ens_p)
            self.assertIn("subject_appearance_reference", ens_p)

            # Per-chunk anchor cut & anchor_end hash + render wiring
            (pdir / "audio").mkdir(parents=True, exist_ok=True)
            (pdir / "work" / "anchors").mkdir(parents=True, exist_ok=True)
            _write_wav(pdir / "audio" / "master_audio.wav", dur_s=15.0)
            _make_jpg(self.ffmpeg, pdir / "work" / "anchors" / "A01.jpg", color="navy")
            _make_jpg(self.ffmpeg, pdir / "work" / "anchors" / "A02.jpg", color="darkred")
            _make_jpg(self.ffmpeg, pdir / "work" / "anchors" / "A03.jpg", color="darkgreen")
            cfg_path = pdir / "chunk_anchor_proj.json"
            cfg = {
                "project": {"name": "ChunkAnchor", "master_audio": "audio/master_audio.wav", "fps": 24, "total_duration": 10.0},
                "profiles_file": str(WORKSPACE_ROOT / "model_profiles.json"),
                "models": {"default_video_renderer": 1, "default_video_resolution": 1},
                "anchors": [
                    {"filename": "A01.jpg", "prompt": "a1"},
                    {"filename": "A02.jpg", "prompt": "a2"},
                    {"filename": "A03.jpg", "prompt": "a3"},
                ],
                "scenes": [{
                    "id": "S01", "start": 0.0, "end": 10.0, "mode": "silent_locked", "stem": "silent",
                    "anchor": "A01.jpg", "seed": 100, "prompt": "Base prompt",
                    "chunks": [
                        {"id": "c01", "start_offset": 0.0, "end_offset": 5.0, "prompt": "First", "seed": 101},
                        {"id": "c02", "start_offset": 5.0, "end_offset": 10.0, "prompt": "Cut shot", "seed": 102, "anchor": "A02.jpg", "anchor_end": "A03.jpg"},
                    ],
                }],
            }
            cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
            ctx = ProjectContext(cfg_path)
            sc = ctx.scenes[0]
            h1 = compute_scene_chain_hash_extras(ctx, sc)
            self.assertEqual(h1["chunks"][1].get("a"), "A02.jpg")
            self.assertEqual(h1["chunks"][1].get("ae"), "A03.jpg")

            seen_tasks: list[dict] = []
            orig_make = ctx.make_video_task
            def _spy_make(*args, **kwargs):
                t = orig_make(*args, **kwargs)
                seen_tasks.append(dict(t))
                return t

            with mock.patch.object(ctx, "make_video_task", side_effect=_spy_make):
                out_mp4 = ctx.renders_dir / "S01_silent_832x480.mp4"
                t_parent = ctx.make_video_task("S01_silent_832x480", sc["prompt"], 120, 100, pdir / "work" / "anchors" / "A01.jpg", None, ctx.resolve_video_renderer(sc)[1], sc=sc)
                seen_tasks.clear()
                render_scene_chunks(ctx, None, sc, "S01_silent_832x480", out_mp4, t_parent, "h_cut", ctx.load_state_hashes(), 1, 1, "TEST", dummy_render=True)
            self.assertEqual(len(seen_tasks), 2)
            # Chunk 2 had explicit anchor='A02.jpg' & anchor_end='A03.jpg' -> fresh cut (no video_source, SE prompt type)
            self.assertTrue(str(seen_tasks[1].get("image_start", "")).endswith("A02.jpg"))
            self.assertTrue(str(seen_tasks[1].get("image_end", "")).endswith("A03.jpg"))
            self.assertNotIn("video_source", seen_tasks[1])
            self.assertEqual(seen_tasks[1].get("image_prompt_type"), "SE")
            self.assertTrue(out_mp4.is_file() and out_mp4.stat().st_size > 1000)

    def test_08_chunk_strip_media_serving_and_stale_chunk_status_clearing(self):
        """Chunk strip JPGs serve via /media/<slug>/renders/chunks/ and finished chunks clear live engine status."""
        import io
        from pipeline.seamless_chain import render_scene_chunks

        class _MediaHandler:
            def __init__(self, path: str):
                self.path = path
                self.headers = {}
                self.status = None
                self.resp_headers = {}
                self.wfile = io.BytesIO()
                self.err_payload = None
            def send_response(self, code):
                self.status = int(code)
            def send_header(self, k, v):
                self.resp_headers[k] = v
            def end_headers(self):
                pass
            def send_error_json(self, message, status=400):
                self.status = int(status)
                self.err_payload = {"error": message}

        class _ChainHandler:
            def __init__(self):
                self.status = 200
                self.payload = None
            def send_json(self, data, status=200):
                self.status = int(status)
                self.payload = data
            def send_error_json(self, message, status=400):
                self.status = int(status)
                self.payload = {"error": message}

        with tempfile.TemporaryDirectory(prefix="mvg_chunk_media_") as td:
            pdir = Path(td) / "chunk_media_proj"
            (pdir / "audio").mkdir(parents=True, exist_ok=True)
            (pdir / "work" / "anchors").mkdir(parents=True, exist_ok=True)
            _write_wav(pdir / "audio" / "master_audio.wav", dur_s=12.0)
            _make_jpg(self.ffmpeg, pdir / "work" / "anchors" / "A01.jpg", color="teal")
            cfg_path = pdir / "chunk_media_proj.json"
            cfg = {
                "project": {"name": "ChunkMedia", "master_audio": "audio/master_audio.wav", "fps": 24, "total_duration": 10.0},
                "profiles_file": str(WORKSPACE_ROOT / "model_profiles.json"),
                "models": {"default_video_renderer": 1, "default_video_resolution": 1},
                "anchors": [{"filename": "A01.jpg", "prompt": "a1"}],
                "scenes": [{
                    "id": "S01", "start": 0.0, "end": 10.0, "mode": "silent_locked", "stem": "silent",
                    "anchor": "A01.jpg", "seed": 200, "prompt": "Lobby glide",
                    "chunks": [
                        {"id": "c01", "start_offset": 0.0, "end_offset": 5.0, "prompt": "beat one", "seed": 201},
                        {"id": "c02", "start_offset": 5.0, "end_offset": 10.0, "prompt": "beat two", "seed": 202},
                    ],
                }],
            }
            cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
            ctx = ProjectContext(cfg_path)
            sc = ctx.scenes[0]
            out_name = "S01_silent_832x480"
            out_mp4 = ctx.renders_dir / f"{out_name}.mp4"
            t_parent = ctx.make_video_task(out_name, sc["prompt"], 120, 200, pdir / "work" / "anchors" / "A01.jpg", None, ctx.resolve_video_renderer(sc)[1], sc=sc)
            render_scene_chunks(ctx, None, sc, out_name, out_mp4, t_parent, "h_media", ctx.load_state_hashes(), 1, 1, "TEST", dummy_render=True)

            # 1. Verify render_scene_chunks cleared chunk_id in engine_status after completion
            eng_st = ctx.jobs_dir / f"engine_status_local__{out_name}.json"
            self.assertTrue(eng_st.is_file())
            eng_d = json.loads(eng_st.read_text(encoding="utf-8"))
            self.assertEqual(eng_d.get("chunk_id"), "")
            # Even with a stale reason lingering on another field, empty chunk_id means not live
            eng_d["reason"] = "MISSING FILE (c01 1/2)"
            eng_st.write_text(json.dumps(eng_d), encoding="utf-8")

            req_proj = lambda h, s, slug: (pdir, cfg_path)
            ch_h = _ChainHandler()
            with mock.patch.object(server, "compute_fast_project_queue", return_value=[]):
                ok_g = server_chain.handle_chain_get(ch_h, server, "/api/project/chunk_media_proj/scene/S01/chunks", {}, req_proj)
            self.assertTrue(ok_g)
            c01, c02 = ch_h.payload["chunks"][0], ch_h.payload["chunks"][1]
            self.assertFalse(c01["rendering"])
            self.assertTrue(c01["rendered"])
            self.assertIn("/media/chunk_media_proj/renders/chunks/S01/", c01["strip_url"])

            # 2. Verify /media/<slug>/renders/chunks/... serves strip JPG with HTTP 200
            from ui import server_media
            strip_subpath = c01["strip_url"].split("/media/", 1)[1].split("?", 1)[0]
            mh = _MediaHandler(f"/media/{strip_subpath}")
            with mock.patch.object(server, "PROJECTS_DIR", pdir.parent):
                server_media.handle_media_stream(mh, strip_subpath)
            self.assertEqual(mh.status, 200)
            self.assertGreater(len(mh.wfile.getvalue()), 500)

            # 3. Path traversal under renders/ must be forbidden
            mh_bad = _MediaHandler("/media/chunk_media_proj/renders/../chunk_media_proj.json")
            with mock.patch.object(server, "PROJECTS_DIR", pdir.parent):
                server_media.handle_media_stream(mh_bad, "chunk_media_proj/renders/../chunk_media_proj.json")
            self.assertEqual(mh_bad.status, 403)

    def test_09_stage3_chunk_placeholder_start_anchors(self):
        """Stage 3 placeholders include per-chunk start anchors, merge continuations, and invalidate on anchor updates."""
        from pipeline.media_utils import probe_video_duration, probe_video_frames
        from pipeline.stage3_master import assemble_progressive_master, resolve_placeholder_segments

        ffprobe_bin = self.ffmpeg.with_name("ffprobe.exe" if self.ffmpeg.name.lower().endswith(".exe") else "ffprobe")

        def _mean_rgb(mp4_p: Path, ts: float) -> tuple[float, float, float]:
            buf = subprocess.check_output(
                [str(self.ffmpeg), "-v", "error", "-ss", f"{ts:.2f}", "-i", str(mp4_p), "-vframes", "1", "-pix_fmt", "rgb24", "-f", "rawvideo", "-"]
            )
            n = max(1, len(buf) // 3)
            return (sum(buf[0::3]) / n, sum(buf[1::3]) / n, sum(buf[2::3]) / n)

        with tempfile.TemporaryDirectory(prefix="mvg_chunk_ph_") as td:
            pdir = Path(td) / "chunk_ph_proj"
            (pdir / "audio").mkdir(parents=True, exist_ok=True)
            (pdir / "work" / "anchors").mkdir(parents=True, exist_ok=True)
            _write_wav(pdir / "audio" / "master_audio.wav", dur_s=8.0)
            _make_jpg(self.ffmpeg, pdir / "work" / "anchors" / "A01.jpg", color="red")
            _make_jpg(self.ffmpeg, pdir / "work" / "anchors" / "A02.jpg", color="blue")
            cfg_path = pdir / "chunk_ph_proj.json"
            cfg = {
                "project": {"name": "ChunkPH", "master_audio": "audio/master_audio.wav", "master_resolution": "832x480", "fps": 24, "total_duration": 8.0, "fade_out_last_scene_seconds": 0},
                "profiles_file": str(WORKSPACE_ROOT / "model_profiles.json"),
                "models": {"default_video_renderer": 1, "default_video_resolution": 1},
                "anchors": [
                    {"filename": "A01.jpg", "prompt": "a1"},
                    {"filename": "A02.jpg", "prompt": "a2"},
                    {"filename": "A03.jpg", "prompt": "a3"},
                ],
                "scenes": [
                    {
                        "id": "S01", "start": 0.0, "end": 6.0, "mode": "silent_locked", "stem": "silent",
                        "anchor": "A01.jpg", "seed": 200, "prompt": "Scene 1",
                        "chunks": [
                            {"id": "c01", "start_offset": 0.0, "end_offset": 1.5, "prompt": "seg1"},
                            {"id": "c02", "start_offset": 1.5, "end_offset": 3.0, "prompt": "seg2"},
                            {"id": "c03", "start_offset": 3.0, "end_offset": 4.5, "anchor": "A02.jpg", "prompt": "seg3"},
                            {"id": "c04", "start_offset": 4.5, "end_offset": 6.0, "prompt": "seg4"},
                        ],
                    },
                    {
                        "id": "S02", "start": 6.0, "end": 8.0, "mode": "silent_locked", "stem": "silent",
                        "anchor": "A03.jpg", "seed": 210, "prompt": "Scene 2",
                        "chunks": [
                            {"id": "c01", "start_offset": 0.0, "end_offset": 1.0, "anchor": "A03.jpg", "prompt": "s2c1"},
                            {"id": "c02", "start_offset": 1.0, "end_offset": 2.0, "anchor": "A01.jpg", "prompt": "s2c2"},
                        ],
                    },
                ],
            }
            cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
            ctx = ProjectContext(cfg_path)
            s01_segs = resolve_placeholder_segments(ctx, ctx.scenes[0], ctx.scenes[0], 0, 144, 0.0)
            self.assertEqual([(s, e, p.name if p else None) for s, e, p in s01_segs], [(0, 72, "A01.jpg"), (72, 144, "A02.jpg")])

            meta = [
                {"id": "S01", "start": 0.0, "end": 6.0, "clip": "S01_silent_832x480.mp4", "mode": "silent_locked", "anchor": "A01.jpg"},
                {"id": "S02", "start": 6.0, "end": 8.0, "clip": "S02_silent_832x480.mp4", "mode": "silent_locked", "anchor": "A03.jpg"},
            ]
            self.assertTrue(assemble_progressive_master(ctx, meta))
            self.assertEqual(probe_video_frames(self.ffmpeg, ctx.master_output), 192)
            self.assertAlmostEqual(float(probe_video_duration(self.ffmpeg, ctx.master_output) or 0.0), 8.0, delta=0.1)

            info = subprocess.check_output(
                [str(ffprobe_bin), "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=pix_fmt,color_range", "-of", "csv=p=0", str(ctx.master_output)],
                text=True,
            ).strip()
            self.assertEqual(info, "yuv420p,tv")

            # Verify c01+c02 hold red (A01), c03+c04 hold blue (A02), S02 c01 missing is dark, S02 c02 holds red (A01)
            r0, _, b0 = _mean_rgb(ctx.master_output, 0.75)
            r1, _, b1 = _mean_rgb(ctx.master_output, 2.25)
            r2, _, b2 = _mean_rgb(ctx.master_output, 3.75)
            r3, _, b3 = _mean_rgb(ctx.master_output, 5.25)
            rs2a = _mean_rgb(ctx.master_output, 6.50)
            rs2b = _mean_rgb(ctx.master_output, 7.50)
            self.assertGreater(r0 - b0, 120)
            self.assertGreater(r1 - b1, 120)
            self.assertGreater(b2 - r2, 120)
            self.assertGreater(b3 - r3, 120)
            self.assertLess(max(rs2a), 20)
            self.assertGreater(rs2b[0] - rs2b[2], 120)

            # Second identical run must hit placeholder cache (mtime unchanged)
            ph1 = next(ctx.trimmed_dir.glob("00_S01_placeholder_*.mp4"))
            ph2 = next(ctx.trimmed_dir.glob("01_S02_placeholder_*.mp4"))
            mt1, mt2 = ph1.stat().st_mtime_ns, ph2.stat().st_mtime_ns
            time.sleep(0.05)
            self.assertTrue(assemble_progressive_master(ctx, meta))
            self.assertEqual(ph1.stat().st_mtime_ns, mt1)
            self.assertEqual(ph2.stat().st_mtime_ns, mt2)

            # Generating missing chunk anchor A03.jpg + updating chunk anchor A02.jpg -> green invalidates and updates master
            time.sleep(0.05)
            _make_jpg(self.ffmpeg, pdir / "work" / "anchors" / "A02.jpg", color="green")
            _make_jpg(self.ffmpeg, pdir / "work" / "anchors" / "A03.jpg", color="green")
            self.assertTrue(assemble_progressive_master(ctx, meta))
            self.assertGreater(ph1.stat().st_mtime_ns, mt1)
            self.assertGreater(ph2.stat().st_mtime_ns, mt2)
            r2_new, g2_new, b2_new = _mean_rgb(ctx.master_output, 3.75)
            rs2a_new = _mean_rgb(ctx.master_output, 6.50)
            self.assertGreater(g2_new - b2_new, 80)
            self.assertGreater(rs2a_new[1] - rs2a_new[2], 80)

    def test_10_micro_blend_and_global_fps_grid_zero_audio_drift(self):
        from pipeline.seam_normalize import stitch_seamless_chunks

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            # 1. Verify micro_blend_frames=2 preserves exact cumulative frame count (no -blend_f * (N-1) drift!)
            c_clips: list[Path] = []
            for idx, (col, nf) in enumerate((("red", 24), ("green", 24), ("blue", 24)), 1):
                cp = tdir / f"c{idx}.mp4"
                subprocess.run(
                    [
                        str(self.ffmpeg), "-y", "-v", "error", "-f", "lavfi",
                        "-i", f"color=c={col}:s=320x180:r=24",
                        "-frames:v", str(nf), "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(cp),
                    ],
                    check=True,
                )
                c_clips.append(cp)
            stitched = tdir / "stitched_mb2.mp4"
            ok = stitch_seamless_chunks(
                self.ffmpeg, c_clips, stitched,
                seam_settings={"color_match": False, "texture_clamp": False, "micro_blend_frames": 2},
                fps=24.0,
            )
            self.assertTrue(ok)
            self.assertEqual(probe_video_frames(self.ffmpeg, stitched), 72)

            # Verify c3 still begins on schedule at t=2.00s..2.96s (frames 48..71, blue channel dominant at 2.50s)
            raw_blue = subprocess.check_output(
                [str(self.ffmpeg), "-v", "error", "-ss", "2.15", "-i", str(stitched), "-frames:v", "1", "-vf", "scale=8:8", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
            )
            self.assertGreater(raw_blue[2] - raw_blue[1], 100)

            # 2. Verify fractional chunk boundaries snap onto global fps grid cleanly (exact sum == exp_f)
            pdir, cfg_path = self._build_proj(tdir, slug="grid_sync_proj")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["scenes"] = [
                {
                    "id": "S01", "start": 1.10, "end": 11.35, "mode": "solo", "stem": "male",
                    "anchor": "A01_start.jpg", "renderer": 1, "prompt": "Sing cleanly", "seed": 301,
                    "chunks": [
                        {"id": "c01", "start_offset": 0.00, "end_offset": 3.58, "prompt": "c1", "seed": 301},
                        {"id": "c02", "start_offset": 3.58, "end_offset": 7.15, "prompt": "c2", "seed": 302},
                        {"id": "c03", "start_offset": 7.15, "end_offset": 10.25, "prompt": "c3", "seed": 303},
                    ],
                }
            ]
            cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
            ctx = ProjectContext(cfg_path)
            state = ctx.load_state_hashes()
            recorded_starts: list[tuple[str, float]] = []
            orig_rsa = ctx.resolve_scene_audio
            def _track_audio(sid, stem_key, start_s, gen_dur, frames):
                recorded_starts.append((sid, start_s))
                return orig_rsa(sid, stem_key, start_s, gen_dur, frames)
            with mock.patch.object(ctx, "resolve_scene_audio", side_effect=_track_audio):
                run_stage2_scenes(ctx, LazyWgpSession(ctx), state, ["ALL"], set(), dummy_render=True, no_stitch=True)
            cstate = json.loads((ctx.renders_dir / "chunks" / "S01" / "chunk_state.json").read_text(encoding="utf-8"))["chunks"]
            total_cf = sum(cstate[k]["frames"] for k in ("c01", "c02", "c03"))
            exp_f = int(round(11.35 * 24)) - int(round(1.10 * 24))
            self.assertEqual(total_cf, exp_f)
            # Chunk audio starts must align to exact (chunk_global_start_frame - eff_ov) / 24
            f1 = int(round(1.10 * 24))
            f2 = int(round((1.10 + 3.58) * 24))
            f3 = int(round((1.10 + 7.15) * 24))
            by_sid = {k: v for k, v in recorded_starts}
            self.assertAlmostEqual(by_sid["S01_c01"], f1 / 24.0, places=4)
            self.assertAlmostEqual(by_sid["S01_c02"], (f2 - 18) / 24.0, places=4)
            self.assertAlmostEqual(by_sid["S01_c03"], (f3 - 18) / 24.0, places=4)


if __name__ == "__main__":
    unittest.main()
