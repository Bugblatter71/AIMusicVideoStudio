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
        self.assertEqual(resolve_overlap_frames(vr["17"], None), 1)
        self.assertEqual(resolve_overlap_frames(vr["17"], {"overlap_frames": 18}), 1)
        self.assertEqual(resolve_overlap_frames(vr["18"], {"overlap_frames": 18}), 1)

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

    def test_11_continue_from_queue_order_eligibility_and_cascade(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdir, cfg_path = self._build_proj(Path(tmp), slug="z_cf_queue_proj")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["scenes"] = [
                {"id": "S01", "start": 0.0, "end": 4.0, "mode": "solo", "stem": "male", "anchor": "A01_start.jpg", "renderer": 1, "prompt": "a", "seed": 11},
                {"id": "S02", "start": 4.0, "end": 8.0, "mode": "solo", "stem": "male", "anchor": "A01_start.jpg", "continue_from": "S01", "renderer": 1, "prompt": "b", "seed": 12},
                {"id": "S03", "start": 8.0, "end": 12.0, "mode": "solo", "stem": "male", "anchor": "A01_start.jpg", "continue_from": "S02", "renderer": 1, "prompt": "c", "seed": 13},
            ]
            cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

            # 1. enforce_continue_from_unit_order: 3-hop reverse order, cycles, and rendering pin
            u_s01 = [{"scene_id": "S01", "status": "queued", "needs_render": True}]
            u_s02 = [{"scene_id": "S02", "continue_from": "S01", "status": "queued", "needs_render": True}]
            u_s03 = [{"scene_id": "S03", "continue_from": "S02", "status": "queued", "needs_render": True}]
            ordered = server_chain.enforce_continue_from_unit_order([u_s03, u_s02, u_s01])
            self.assertEqual([u[0]["scene_id"] for u in ordered], ["S01", "S02", "S03"])

            # Cycle guard terminates without error
            cy_a = [{"scene_id": "A", "continue_from": "B", "status": "queued", "needs_render": True}]
            cy_b = [{"scene_id": "B", "continue_from": "A", "status": "queued", "needs_render": True}]
            cyc_res = server_chain.enforce_continue_from_unit_order([cy_a, cy_b])
            self.assertEqual(len(cyc_res), 2)

            # Actively rendering unit stays pinned ahead even with continue_from
            ren_u = [{"scene_id": "S02", "continue_from": "S01", "status": "rendering", "needs_render": True}]
            q_u = [{"scene_id": "S01", "status": "queued", "needs_render": True}]
            pinned = server_chain.enforce_continue_from_unit_order([ren_u, q_u])
            self.assertEqual([u[0]["scene_id"] for u in pinned], ["S02", "S01"])

            # 2. Manual reorder / move snaps dependent S02 back after queued S01
            with mock.patch.object(server, "PROJECTS_DIR", pdir.parent):
                items = server.compute_fast_project_queue("z_cf_queue_proj", force_recheck=True)
                self.assertEqual([x["scene_id"] for x in items if x.get("stage") != "anchor"], ["S01", "S02", "S03"])
                s02_fn = next(x["output_filename"] for x in items if x.get("scene_id") == "S02")
                s01_fn = next(x["output_filename"] for x in items if x.get("scene_id") == "S01")
                reordered = server.reorder_in_project_queue("z_cf_queue_proj", item_id=s02_fn, target_id=s01_fn, position="before")
                self.assertEqual([x["scene_id"] for x in reordered if x.get("stage") != "anchor"], ["S01", "S02", "S03"])
                moved = server.move_in_project_queue("z_cf_queue_proj", s02_fn, direction="up")
                self.assertEqual([x["scene_id"] for x in moved if x.get("stage") != "anchor"], ["S01", "S02", "S03"])

            # 3. Runtime eligibility blocks S02 when S01 is queued, rendering, or failed; unblocks when completed
            for block_st, block_nr in (("queued", True), ("rendering", True), ("failed", False)):
                q = [
                    {"scene_id": "S02", "continue_from": "S01", "output_filename": "S02_solo", "status": "queued", "needs_render": True},
                    {"scene_id": "S01", "output_filename": "S01_solo", "status": block_st, "needs_render": block_nr},
                ]
                _, picked = pick_next_eligible_item(q, "local", server)
                if block_st == "queued":
                    self.assertEqual((picked or {}).get("scene_id"), "S01")
                else:
                    self.assertIsNone(picked, f"Expected S02 blocked while S01 is {block_st}")
            q_ready = [
                {"scene_id": "S02", "continue_from": "S01", "output_filename": "S02_solo", "status": "queued", "needs_render": True},
                {"scene_id": "S01", "output_filename": "S01_solo", "status": "completed", "needs_render": False},
            ]
            _, picked_ok = pick_next_eligible_item(q_ready, "local", server)
            self.assertEqual((picked_ok or {}).get("scene_id"), "S02")

            # 4. Mid-run cascade re-queues completed/skipped downstream scenes and preserves rendering/forced/unrelated
            c_items = [
                {"scene_id": "S01", "output_filename": "S01_solo", "status": "completed", "needs_render": False},
                {"scene_id": "S02", "continue_from": "S01", "output_filename": "S02_solo", "status": "skipped", "needs_render": False, "user_skipped_hash": "h1", "user_skipped_anchor_mtime": 1.0},
                {"scene_id": "S02b", "continue_from": "S01", "output_filename": "S02b_solo", "status": "queued", "needs_render": True, "reason": "FORCED"},
                {"scene_id": "S02c", "continue_from": "S01", "output_filename": "S02c_solo", "status": "rendering", "needs_render": True},
                {"scene_id": "S99", "continue_from": "S98", "output_filename": "S99_solo", "status": "completed", "needs_render": False},
            ]
            cascaded = server_chain.cascade_continue_from_dependents(c_items, "S01")
            self.assertEqual([x["scene_id"] for x in cascaded], ["S02", "S02b"])
            self.assertEqual(c_items[1]["status"], "queued")
            self.assertTrue(c_items[1]["needs_render"])
            self.assertEqual(c_items[1]["reason"], "UPSTREAM S01 NEWER ON DISK")
            self.assertNotIn("user_skipped_hash", c_items[1])
            self.assertNotIn("user_skipped_anchor_mtime", c_items[1])
            self.assertEqual(c_items[2]["reason"], "FORCED")
            self.assertEqual(c_items[3]["status"], "rendering")
            self.assertEqual(c_items[4]["status"], "completed")

    def test_12_seamless_chain_js_c01_upstream_tail_toggle(self):
        js_path = WORKSPACE_ROOT / "work" / "ui" / "static" / "js" / "seamless_chain.js"
        node_script = rf"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const code = fs.readFileSync({json.dumps(str(js_path))}, "utf8");
const elements = {{}};
const listeners = {{}};
const hostEl = {{
  _html: "",
  contains: () => false,
  set innerHTML(v) {{
    this._html = String(v);
    Object.keys(elements).forEach((k) => {{ if (k !== "seamlessChainHost") delete elements[k]; }});
  }},
  get innerHTML() {{ return this._html; }},
  querySelectorAll(sel) {{
    if (sel !== "[data-chunk-field]") return [];
    const out = [];
    const re = /<(select|input|textarea)\b([^>]*data-chunk-field="([^"]+)"[^>]*)>([\s\S]*?)<\/\1>/gi;
    let m;
    while ((m = re.exec(this._html)) !== null) {{
      const attrs = m[2], fld = m[3], inner = m[4];
      const idxM = attrs.match(/data-chunk-idx="(\d+)"/);
      const ci = idxM ? idxM[1] : "0";
      const key = fld + ":" + ci;
      const el = {{
        dataset: {{ chunkField: fld, chunkIdx: ci }},
        value: "",
        optionsHtml: inner,
        style: {{}},
        addEventListener(ev, fn) {{ listeners[key + ":" + ev] = fn; }},
      }};
      elements[key] = el;
      out.push(el);
    }}
    return out;
  }},
}};
const docListeners = {{}};
const context = {{
  window: {{
    state: {{
      currentSlug: "demo",
      isDirty: false,
      projectData: {{
        models: {{ default_video_renderer: "1", default_backend: "local" }},
        anchors: [{{ filename: "A18.jpg" }}, {{ filename: "A21m.jpg" }}],
        scenes: [
          {{ id: "S18", start: 0, end: 5, mode: "silent_locked" }},
          {{
            id: "S19", start: 5, end: 15, mode: "solo", anchor: "A18.jpg",
            chunks: [
              {{ id: "c01", start_offset: 0, end_offset: 5, seed: 1 }},
              {{ id: "c02", start_offset: 5, end_offset: 10, seed: 2 }},
            ],
          }},
        ],
      }},
      modelsCatalog: {{ video_renderers: {{ "1": {{ model_type: "minimax_h3_fl2va_pruned_pdd" }} }} }},
      renderQueue: [],
    }},
    addEventListener() {{}},
    markProjectDirty() {{ context.window._dirtyCount = (context.window._dirtyCount || 0) + 1; }},
    redrawTimeline() {{}},
    showToast() {{}},
  }},
  document: {{
    activeElement: null,
    getElementById(id) {{ return id === "seamlessChainHost" ? hostEl : null; }},
    addEventListener(ev, fn) {{ docListeners[ev] = fn; }},
  }},
  fetch: async () => ({{ ok: false, json: async () => ({{}}) }}),
  requestAnimationFrame: null,
  console, Number, String, Boolean, Array, Object, Set, JSON, Math, RegExp, encodeURIComponent,
}};
context.window.window = context.window;
vm.runInNewContext(code, context);
const sc = context.window.state.projectData.scenes[1];
context.window.renderSeamlessChainPanel(sc);
assert.ok(hostEl._html.includes('value="__UPSTREAM_TAIL__"'));
assert.ok(!hostEl._html.includes('value="__SCENE_START__"'));
// Confirm c02 Start Img does not include __UPSTREAM_TAIL__
const c02Start = hostEl._html.split('data-chunk-field="anchor" data-chunk-idx="1"')[1].split('</select>')[0];
assert.ok(!c02Start.includes('__UPSTREAM_TAIL__'));
// Select __UPSTREAM_TAIL__ on c01 -> sets continue_from="prev", clears c01.anchor
elements["anchor:0"].value = "__UPSTREAM_TAIL__";
listeners["anchor:0:change"]({{ target: elements["anchor:0"] }});
assert.strictEqual(sc.continue_from, "prev");
assert.strictEqual(sc.chunks[0].anchor, undefined);
assert.ok(context.window._dirtyCount >= 1);
assert.ok(hostEl._html.includes("Auto (Upstream Tail)"));
assert.ok(hostEl._html.includes('value="__SCENE_START__"'));
assert.ok(hostEl._html.includes('<option value="prev" selected>Previous Scene (Auto)</option>'));
// Select __SCENE_START__ on c01 -> clears continue_from
elements["anchor:0"].value = "__SCENE_START__";
listeners["anchor:0:change"]({{ target: elements["anchor:0"] }});
assert.strictEqual(sc.continue_from, undefined);
assert.strictEqual(sc.chunks[0].anchor, undefined);
assert.ok(hostEl._html.includes('value="__UPSTREAM_TAIL__"'));
console.log("C01_UPSTREAM_TAIL_TOGGLE_OK");
"""
        res = subprocess.run(["node", "-e", node_script], cwd=str(WORKSPACE_ROOT), capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"Node VM failed:\nSTDOUT:{res.stdout}\nSTDERR:{res.stderr}")
        self.assertIn("C01_UPSTREAM_TAIL_TOGGLE_OK", res.stdout)

    def test_13_wan22_oneframe_overlap_tail_and_reuse(self):
        """Model #17 (i2v_2_2) clamps overlap to 1f even with seam overlap_frames=18 and refreshes stale multi-frame chunk tails."""
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pdir, cfg_path = self._build_proj(tdir, slug="z_wan22_ov1")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["scenes"] = [
                {
                    "id": "S15", "start": 0.0, "end": 6.0, "mode": "silent_locked", "stem": "silent",
                    "anchor": "A01_start.jpg", "renderer": 17, "prompt": "Gong shot", "seed": 700,
                    "seam_settings": {"overlap_frames": 18, "color_match": True, "texture_clamp": True, "micro_blend_frames": 0},
                    "chunks": [
                        {"id": "c01", "start_offset": 0.0, "end_offset": 3.0, "seed": 701, "prompt": "c1"},
                        {"id": "c02", "start_offset": 3.0, "end_offset": 6.0, "seed": 702, "prompt": "c2"},
                    ],
                }
            ]
            cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
            ctx = ProjectContext(cfg_path)
            state = ctx.load_state_hashes()
            run_stage2_scenes(ctx, LazyWgpSession(ctx), state, ["ALL"], set(), dummy_render=True, no_stitch=True)
            tail1 = ctx.renders_dir / "chunks" / "S15" / "S15_silent_832x480__c01_tail.mp4"
            self.assertTrue(tail1.is_file())
            self.assertEqual(probe_video_frames(self.ffmpeg, tail1), 1)

            # Simulate stale 17f tail from before fix + failed c02 -> rerun reuses c01, re-extracts 1f tail, passes overlap=1
            extract_lossless_tail(self.ffmpeg, ctx.renders_dir / "chunks" / "S15" / "S15_silent_832x480__c01.mp4", 17, tail1)
            self.assertEqual(probe_video_frames(self.ffmpeg, tail1), 17)
            ctx.start_chunk_id = "c02"
            seen_tasks: list[dict] = []
            orig_make = ctx.make_video_task
            def _spy_make(*args, **kwargs):
                res = orig_make(*args, **kwargs)
                seen_tasks.append(dict(res))
                return res
            with mock.patch.object(ctx, "make_video_task", side_effect=_spy_make):
                run_stage2_scenes(ctx, LazyWgpSession(ctx), state, ["ALL"], set(), dummy_render=True, no_stitch=True)
            c_tasks = [t for t in seen_tasks if "__c" in str(t.get("output_filename") or "")]
            self.assertEqual([Path(t["output_filename"]).name for t in c_tasks], ["S15_silent_832x480__c02"])
            self.assertEqual(c_tasks[0]["sliding_window_overlap"], 1)
            self.assertEqual(probe_video_frames(self.ffmpeg, tail1), 1)

    def test_14_interrupted_multichunk_resumes_skipping_completed_chunks(self):
        """When a multi-chunk scene fails/cancels mid-chain (even with a prior take restored and targeted FORCED reason),
        re-running reuses already completed chunks without re-rendering them."""
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pdir, cfg_path = self._build_proj(tdir, slug="z_resume_chunks")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["scenes"] = [
                {
                    "id": "S01", "start": 0.0, "end": 12.0, "mode": "solo", "stem": "male",
                    "anchor": "A01_start.jpg", "renderer": 1, "prompt": "Base shot", "seed": 800,
                    "chunks": [
                        {"id": "c01", "start_offset": 0.0, "end_offset": 4.0, "seed": 801, "prompt": "c1"},
                        {"id": "c02", "start_offset": 4.0, "end_offset": 8.0, "seed": 802, "prompt": "c2"},
                        {"id": "c03", "start_offset": 8.0, "end_offset": 12.0, "seed": 803, "prompt": "c3"},
                    ],
                }
            ]
            cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
            ctx = ProjectContext(cfg_path)
            state = ctx.load_state_hashes()

            # Create an existing older take on disk so targeted CLI triggers "FORCED (...)" after restore
            run_stage2_scenes(ctx, LazyWgpSession(ctx), state, ["S01"], set(), dummy_render=True, no_stitch=True)
            cdir = ctx.renders_dir / "chunks" / "S01"
            stem = "S01_solo_832x480"

            # Change model seed/prompt on c01 & c02, and interrupt on c02 (e.g. Wan2GP crash mid-chunk)
            cfg2 = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg2["scenes"][0]["seed"] = 900
            cfg2["scenes"][0]["chunks"][0]["seed"] = 901
            cfg2["scenes"][0]["chunks"][1]["seed"] = 902
            cfg2["scenes"][0]["chunks"][2]["seed"] = 903
            cfg_path.write_text(json.dumps(cfg2, indent=2), encoding="utf-8")

            from pipeline import seam_normalize
            import pipeline.seamless_chain as sc_mod
            ctx2 = ProjectContext(cfg_path)
            state2 = ctx2.load_state_hashes()
            rendered_on_fail: list[str] = []
            orig_strip = sc_mod.strip_overlap_with_pin
            def _fail_c02(ff, raw_clip, *a, **kw):
                rendered_on_fail.append(raw_clip.name)
                if "__c02" in raw_clip.name:
                    raise RuntimeError("Simulated mid-scene interruption on c02")
                return orig_strip(ff, raw_clip, *a, **kw)
            with mock.patch.object(sc_mod, "strip_overlap_with_pin", side_effect=_fail_c02):
                with self.assertRaises(RuntimeError):
                    run_stage2_scenes(ctx2, LazyWgpSession(ctx2), state2, ["S01"], set(), dummy_render=True, no_stitch=True)
            self.assertEqual(len(rendered_on_fail), 2)
            c01_mp4 = cdir / f"{stem}__c01.mp4"
            c01_mt = c01_mp4.stat().st_mtime_ns
            cs_mid = json.loads((cdir / "chunk_state.json").read_text(encoding="utf-8"))
            self.assertTrue(cs_mid.get("in_progress"))
            self.assertFalse(cs_mid.get("complete"))

            # Resume targeted single-scene run (no --from-chunk, reason has FORCED): must skip c01 and render only c02 + c03
            time.sleep(0.05)
            ctx3 = ProjectContext(cfg_path)
            state3 = ctx3.load_state_hashes()
            resumed_chunks: list[str] = []
            def _spy_resume(ff, raw_clip, *a, **kw):
                resumed_chunks.append(raw_clip.name)
                return orig_strip(ff, raw_clip, *a, **kw)
            with mock.patch.object(sc_mod, "strip_overlap_with_pin", side_effect=_spy_resume):
                run_stage2_scenes(ctx3, LazyWgpSession(ctx3), state3, ["S01"], set(), dummy_render=True, no_stitch=True)
            self.assertEqual(len(resumed_chunks), 2)
            self.assertFalse(any("__c01" in n for n in resumed_chunks), f"c01 must be reused, got {resumed_chunks}")
            self.assertTrue(any("__c02" in n for n in resumed_chunks))
            self.assertTrue(any("__c03" in n for n in resumed_chunks))
            self.assertEqual(c01_mp4.stat().st_mtime_ns, c01_mt)
            cs_done = json.loads((cdir / "chunk_state.json").read_text(encoding="utf-8"))
            self.assertFalse(cs_done.get("in_progress"))
            self.assertTrue(cs_done.get("complete"))

            # Subsequent explicit ["S01"] FORCED re-roll when already complete cleanly re-renders from c01
            time.sleep(0.05)
            ctx4 = ProjectContext(cfg_path)
            state4 = ctx4.load_state_hashes()
            reroll_chunks: list[str] = []
            def _spy_reroll(ff, raw_clip, *a, **kw):
                reroll_chunks.append(raw_clip.name)
                return orig_strip(ff, raw_clip, *a, **kw)
            with mock.patch.object(sc_mod, "strip_overlap_with_pin", side_effect=_spy_reroll):
                run_stage2_scenes(ctx4, LazyWgpSession(ctx4), state4, ["S01"], set(), dummy_render=True, no_stitch=True)
            self.assertEqual(len(reroll_chunks), 3)

    def test_12_remove_individual_chunk_api_cache_and_ui(self):
        """Users can remove individual chunks via /chunks/remove (preserving earlier chunk caches) and Revert to unchunked when <2 remain."""
        import subprocess
        from work.pipeline.context import ProjectContext
        from work.pipeline.upscale import resolve_scene_canonical_stem
        from work.ui import server, server_chain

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
            pdir, cfg_path = self._build_proj(Path(tmp), slug="rm_chunk_proj")
            req_proj = lambda h, s, slug: (pdir, cfg_path)
            p_data = json.loads(cfg_path.read_text(encoding="utf-8"))
            p_data["scenes"][0]["start"] = 0.0
            p_data["scenes"][0]["end"] = 12.0
            p_data["scenes"][0]["chunks"] = [
                {"id": "c01", "start_offset": 0.0, "end_offset": 4.0, "prompt": "beat 1", "seed": 111},
                {"id": "c02", "start_offset": 4.0, "end_offset": 8.0, "prompt": "beat 2", "seed": 222},
                {"id": "c03", "start_offset": 8.0, "end_offset": 12.0, "prompt": "beat 3", "seed": 333},
            ]
            cfg_path.write_text(json.dumps(p_data, indent=2), encoding="utf-8")

            ctx = ProjectContext(cfg_path)
            _, vrspec = ctx.resolve_video_renderer(ctx.scenes[0])
            stem, _, _ = resolve_scene_canonical_stem(ctx.scenes[0], ctx.renders_dir, ctx.resolve_scene_resolution(ctx.scenes[0], vrspec))
            cdir = ctx.renders_dir / "chunks" / "S01"
            cdir.mkdir(parents=True, exist_ok=True)
            for cid in ("c01", "c02", "c03"):
                (cdir / f"{stem}__{cid}.mp4").write_bytes(b"MP4" * 600)
                (cdir / f"{stem}__{cid}_tail.mp4").write_bytes(b"TAIL" * 300)
                (cdir / f"{stem}__{cid}_strip.jpg").write_bytes(b"JPG" * 200)
            (cdir / "chunk_state.json").write_text(json.dumps({
                "hash": "full_hash",
                "chunks": {cid: {"hash": f"h_{cid}"} for cid in ("c01", "c02", "c03")},
            }), encoding="utf-8")

            h = _FakeHandler()
            with mock.patch.object(server, "compute_fast_project_queue", return_value=[]):
                # 1. Removing last chunk c03 merges duration into c02, preserves untouched c01 cache, invalidates c02 & c03
                ok = server_chain.handle_chain_post(h, server, "/api/project/rm_chunk_proj/scene/S01/chunks/remove", {"chunk_id": "c03"}, req_proj)
                self.assertTrue(ok)
                self.assertEqual(h.status, 200)
                self.assertEqual([(c["id"], c["start_offset"], c["end_offset"]) for c in h.payload["chunks"]], [("c01", 0.0, 4.0), ("c02", 4.0, 12.0)])
                self.assertTrue(h.payload["chunks"][0]["rendered"])
                self.assertFalse(h.payload["chunks"][1]["rendered"])
                self.assertTrue((cdir / f"{stem}__c01.mp4").is_file())
                self.assertFalse((cdir / f"{stem}__c02.mp4").exists())
                self.assertFalse((cdir / f"{stem}__c03.mp4").exists())

                # 2. Removing first chunk c01 of [c01, c02] reverts to unchunked scene cleanly
                ok2 = server_chain.handle_chain_post(h, server, "/api/project/rm_chunk_proj/scene/S01/chunks/remove", {"chunk_id": "c01"}, req_proj)
                self.assertTrue(ok2)
                self.assertEqual(h.status, 200)
                self.assertEqual(h.payload["chunks"], [])
                saved_sc = h.payload["project"]["scenes"][0]
                self.assertNotIn("chunks", saved_sc)

                # 3. Removing middle chunk c02 of 3 chunks absorbs c02 into c01 and shifts c03 -> c02; c01 from index 0 merges start_offset=0
                p2 = json.loads(cfg_path.read_text(encoding="utf-8"))
                p2["scenes"][0]["chunks"] = [
                    {"id": "c01", "start_offset": 0.0, "end_offset": 3.0, "prompt": "p1", "seed": 1},
                    {"id": "c02", "start_offset": 3.0, "end_offset": 7.0, "prompt": "p2", "seed": 2},
                    {"id": "c03", "start_offset": 7.0, "end_offset": 12.0, "prompt": "p3", "seed": 3},
                ]
                cfg_path.write_text(json.dumps(p2, indent=2), encoding="utf-8")
                server_chain.handle_chain_post(h, server, "/api/project/rm_chunk_proj/scene/S01/chunks/remove", {"chunk_id": "c02"}, req_proj)
                self.assertEqual([(c["id"], c["start_offset"], c["end_offset"]) for c in h.payload["chunks"]], [("c01", 0.0, 7.0), ("c02", 7.0, 12.0)])
                self.assertEqual([c["prompt"] for c in h.payload["chunks"]], ["p1", "p3"])

                # 4. Locked scene refuses /chunks/remove with 409 Conflict
                p3 = json.loads(cfg_path.read_text(encoding="utf-8"))
                p3["scenes"][0]["locked"] = True
                cfg_path.write_text(json.dumps(p3, indent=2), encoding="utf-8")
                server_chain.handle_chain_post(h, server, "/api/project/rm_chunk_proj/scene/S01/chunks/remove", {"chunk_id": "c01"}, req_proj)
                self.assertEqual(h.status, 409)

        # 5. Frontend seamless_chain.js renders .btn-remove-chunk per chunk and posts /chunks/remove on click
        node_script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const els = {};
let lastHostHtml = "";
const btnListeners = [];
const hostEl = {
  id: "seamlessChainHost",
  set innerHTML(v) { lastHostHtml = v; btnListeners.length = 0; },
  get innerHTML() { return lastHostHtml; },
  querySelectorAll(sel) {
    if (sel === ".btn-remove-chunk") {
      return [
        { dataset: { chunkId: "c02", chunkIdx: "1" }, addEventListener: (ev, fn) => { if (ev === "click") btnListeners.push(fn); } },
      ];
    }
    return [];
  },
  querySelector() { return null; },
  contains() { return false; },
};
els["seamlessChainHost"] = hostEl;
const mkStub = (id) => els[id] || (els[id] = { id, value: "", style: {}, checked: false, dataset: {}, addEventListener() {}, querySelectorAll: () => [] });

let fetched = [];
const ctx = {
  console, Math, Date, JSON, Map, Set, Array, Object, Number, String, Boolean, encodeURIComponent,
  requestAnimationFrame: null,
  document: { activeElement: null, getElementById: (id) => mkStub(id), addEventListener() {} },
  window: null,
  fetch: async (url, opts) => {
    fetched.push({ url, body: opts?.body ? JSON.parse(opts.body) : null });
    if (String(url).endsWith("/chunks/remove")) {
      return {
        ok: true,
        json: async () => ({
          success: true, scene_id: "S01",
          chunks: [{ id: "c01", start_offset: 0, end_offset: 8, prompt: "p1", seed: 1 }, { id: "c02", start_offset: 8, end_offset: 12, prompt: "p3", seed: 3 }],
          project: { scenes: [{ id: "S01", start: 0, end: 12, mode: "solo", chunks: [{ id: "c01", start_offset: 0, end_offset: 8, prompt: "p1", seed: 1 }, { id: "c02", start_offset: 8, end_offset: 12, prompt: "p3", seed: 3 }] }] },
        }),
      };
    }
    return { ok: true, json: async () => ({ success: true, scene_id: "S01", supported: true, chunks: [] }) };
  },
  state: {
    currentSlug: "rm_proj",
    selectedSceneIdx: 0,
    renderQueue: [],
    projectData: {
      anchors: [],
      models: { default_video_renderer: "1", video_renderers: { "1": { model_type: "wan22" } } },
      scenes: [{
        id: "S01", start: 0, end: 12, mode: "solo",
        chunks: [
          { id: "c01", start_offset: 0, end_offset: 4, prompt: "p1", seed: 1 },
          { id: "c02", start_offset: 4, end_offset: 8, prompt: "p2", seed: 2 },
          { id: "c03", start_offset: 8, end_offset: 12, prompt: "p3", seed: 3 },
        ],
      }],
    },
  },
  addEventListener() {},
  selectScene: () => {},
  loadProjectQueue: () => {},
  showToast: () => {},
  recordHistorySnapshot: () => {},
  patchSavedScenesArrayBaseline: () => {},
  refreshInspectorTabBadges: () => {},
};
ctx.window = ctx; ctx.global = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync("work/ui/static/js/seamless_chain.js", "utf8"), ctx);

ctx.setSeamlessChainCollapsed(false);
ctx.renderSeamlessChainPanel(ctx.state.projectData.scenes[0]);
assert.ok(lastHostHtml.includes("btn-remove-chunk"), "Each chunk card must render Remove button");
assert.ok(lastHostHtml.includes('data-chunk-id="c02"'), "Remove button should carry chunk id");
assert.strictEqual(btnListeners.length, 1);

(async () => {
  await btnListeners[0]();
  const rmCall = fetched.find((f) => String(f.url).endsWith("/chunks/remove"));
  assert.ok(rmCall, "Clicking Remove should POST to /chunks/remove");
  assert.deepStrictEqual(rmCall.body, { chunk_id: "c02", chunk_index: 1 });
  assert.strictEqual(ctx.state.projectData.scenes[0].chunks.length, 2);
  console.log("CHUNK_REMOVE_UI_OK");
})().catch((e) => { console.error(e); process.exit(1); });
"""
        res = subprocess.run(["node", "-e", node_script], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"Node VM failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
        self.assertIn("CHUNK_REMOVE_UI_OK", res.stdout)

    def test_13_edit_chunk_timings_ui_and_cache_staleness(self):
        """Chunk Start/End/Dur inputs adjust adjacent boundaries contiguously without gaps and mark changed/downstream chunks stale."""
        import subprocess
        from work.pipeline.context import ProjectContext
        from work.pipeline.upscale import resolve_scene_canonical_stem
        from work.ui import server, server_chain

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

        # 1. Backend offset staleness detection in GET /chunks and annotate_chain_queue_items
        with tempfile.TemporaryDirectory() as tmp:
            pdir, cfg_path = self._build_proj(Path(tmp), slug="tim_chunk_proj")
            req_proj = lambda h, s, slug: (pdir, cfg_path)
            p_data = json.loads(cfg_path.read_text(encoding="utf-8"))
            p_data["scenes"][0]["start"], p_data["scenes"][0]["end"] = 0.0, 12.0
            p_data["scenes"][0]["chunks"] = [
                {"id": "c01", "start_offset": 0.0, "end_offset": 4.0},
                {"id": "c02", "start_offset": 4.0, "end_offset": 9.0},
                {"id": "c03", "start_offset": 9.0, "end_offset": 12.0},
            ]
            cfg_path.write_text(json.dumps(p_data, indent=2), encoding="utf-8")

            ctx = ProjectContext(cfg_path)
            _, vrspec = ctx.resolve_video_renderer(ctx.scenes[0])
            stem, _, _ = resolve_scene_canonical_stem(ctx.scenes[0], ctx.renders_dir, ctx.resolve_scene_resolution(ctx.scenes[0], vrspec))
            cdir = ctx.renders_dir / "chunks" / "S01"
            cdir.mkdir(parents=True, exist_ok=True)
            for cid in ("c01", "c02", "c03"):
                (cdir / f"{stem}__{cid}.mp4").write_bytes(b"MP4" * 600)
            (cdir / "chunk_state.json").write_text(json.dumps({
                "hash": "old_h",
                "chunks": {
                    "c01": {"hash": "h1", "start_offset": 0.0, "end_offset": 4.0},
                    "c02": {"hash": "h2", "start_offset": 4.0, "end_offset": 8.0},
                    "c03": {"hash": "h3", "start_offset": 8.0, "end_offset": 12.0},
                },
            }), encoding="utf-8")

            h = _FakeHandler()
            ok = server_chain.handle_chain_get(h, server, "/api/project/tim_chunk_proj/scene/S01/chunks", {}, req_proj)
            self.assertTrue(ok)
            self.assertEqual([c["rendered"] for c in h.payload["chunks"]], [True, False, False])

            q_demo = [{"idx": 1, "scene_id": "S01", "filename": f"{stem}.mp4", "output_filename": stem, "status": "queued"}]
            server_chain.annotate_chain_queue_items(q_demo, {"S01": ctx.scenes[0]}, ctx=ctx)
            self.assertEqual([p["status"] for p in q_demo[0]["chunks_progress"]], ["rendered", "pending", "pending"])

        # 2. Frontend Start/End/Dur contiguous edits + clamping in Node VM
        node_script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

let lastHostHtml = "";
const els = { seamlessChainHost: { id: "seamlessChainHost", set innerHTML(v) { lastHostHtml = v; }, get innerHTML() { return lastHostHtml; }, querySelectorAll: () => [], querySelector: () => null, contains: () => false } };
const mkStub = (id) => els[id] || (els[id] = { id, value: "", style: {}, checked: false, dataset: {}, addEventListener() {}, querySelectorAll: () => [] });

let dirtyCount = 0, redrawCount = 0, hdrCount = 0, histCount = 0;
const ctx = {
  console, Math, Date, JSON, Map, Set, Array, Object, Number, String, Boolean, encodeURIComponent,
  requestAnimationFrame: null,
  document: { activeElement: null, getElementById: (id) => mkStub(id), addEventListener() {} },
  fetch: async () => ({ ok: true, json: async () => ({ success: true, scene_id: "S01", supported: true, chunks: [] }) }),
  state: {
    currentSlug: "tim_proj", selectedSceneIdx: 0, renderQueue: [],
    projectData: {
      anchors: [], models: { default_video_renderer: "1", video_renderers: { "1": { model_type: "wan22" } } },
      scenes: [{
        id: "S01", start: 10.0, end: 22.0, mode: "solo",
        chunks: [
          { id: "c01", start_offset: 0, end_offset: 4, prompt: "p1", seed: 1 },
          { id: "c02", start_offset: 4, end_offset: 8, prompt: "p2", seed: 2 },
          { id: "c03", start_offset: 8, end_offset: 12, prompt: "p3", seed: 3 },
        ],
      }],
    },
  },
  addEventListener() {},
  markProjectDirty: () => { dirtyCount++; },
  redrawTimeline: () => { redrawCount++; },
  updateInspectorSceneHeader: () => { hdrCount++; },
  recordHistorySnapshot: () => { histCount++; },
  refreshInspectorTabBadges: () => {},
};
ctx.window = ctx; ctx.global = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync("work/ui/static/js/seamless_chain.js", "utf8"), ctx);

const sc = ctx.state.projectData.scenes[0];
ctx.setSeamlessChainCollapsed(false);
ctx.renderSeamlessChainPanel(sc);
assert.ok(lastHostHtml.includes('data-chunk-timing="start"'), "Start timing input must render");
assert.ok(lastHostHtml.includes('data-chunk-timing="end"'), "End timing input must render");
assert.ok(lastHostHtml.includes('data-chunk-timing="dur"'), "Dur timing input must render");
assert.ok(lastHostHtml.includes("@ 10.0–14.0s"), "Song timeline range annotation must render");

// Move c01 End -> 5.5 shifts c02 Start -> 5.5
assert.strictEqual(ctx._applyChunkTimingEdit(sc, 0, "end", 5.5), true);
assert.strictEqual(sc.chunks[0].end_offset, 5.5);
assert.strictEqual(sc.chunks[1].start_offset, 5.5);

// Change c02 Dur -> 3.0 sets c02 End -> 8.5 & c03 Start -> 8.5
assert.strictEqual(ctx._applyChunkTimingEdit(sc, 1, "dur", 3.0), true);
assert.strictEqual(sc.chunks[1].end_offset, 8.5);
assert.strictEqual(sc.chunks[2].start_offset, 8.5);

// Change c03 (last chunk) Dur -> 2.5 sets c03 Start -> 9.5 & c02 End -> 9.5 while keeping c03 End=12
assert.strictEqual(ctx._applyChunkTimingEdit(sc, 2, "dur", 2.5), true);
assert.strictEqual(sc.chunks[1].end_offset, 9.5);
assert.strictEqual(sc.chunks[2].start_offset, 9.5);
assert.strictEqual(sc.chunks[2].end_offset, 12);

// Extreme out-of-range clamp on c01 End=99 clamps to c02.end_offset - 0.5 = 9.0
assert.strictEqual(ctx._applyChunkTimingEdit(sc, 0, "end", 99), true);
assert.strictEqual(sc.chunks[0].end_offset, 9.0);
assert.strictEqual(sc.chunks[1].start_offset, 9.0);
assert.strictEqual(sc.chunks[1].end_offset, 9.5);

// First chunk Start and last chunk End are locked anchors
assert.strictEqual(ctx._applyChunkTimingEdit(sc, 0, "start", 1.0), false);
assert.strictEqual(ctx._applyChunkTimingEdit(sc, 2, "end", 10.0), false);
console.log("CHUNK_TIMING_EDIT_OK");
"""
        res = subprocess.run(["node", "-e", node_script], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"Node VM failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
        self.assertIn("CHUNK_TIMING_EDIT_OK", res.stdout)

    def test_15_scene_edits_invalidate_affected_chunks(self):
        """Editing scene prompt, seed, negative_prompt, filters, renderer settings, @character looks,
        ref image bytes, or a single chunk prompt must invalidate and re-render affected chunks cleanly
        while keeping untouched earlier chunks cached."""
        import pipeline.seamless_chain as sc_mod

        with tempfile.TemporaryDirectory() as tmp:
            pdir, cfg_path = self._build_proj(Path(tmp), slug="edit_inval")
            ref_img = pdir / "work" / "ref_sheets" / "hero.jpg"
            _make_jpg(self.ffmpeg, ref_img, color="blue", size="320x180")
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["characters"] = {
                "hero": {
                    "id": "hero",
                    "name": "Hero",
                    "kind": "character",
                    "default_look": "main",
                    "physical_traits": "tall silver android",
                    "looks": {
                        "main": {
                            "tag": "@hero",
                            "name": "Main",
                            "description": "wearing matte brushed steel plates",
                            "image_refs": ["work/ref_sheets/hero.jpg"],
                        }
                    },
                }
            }
            cfg["scenes"] = [
                {
                    "id": "S01", "start": 0.0, "end": 10.0, "mode": "solo", "stem": "male",
                    "anchor": "A01_start.jpg", "renderer": 9,
                    "prompt": "Slow dolly toward @hero standing still.",
                    "negative_prompt": "blurry, color",
                    "filters": {"monochrome": False, "face_strength": 0.0},
                    "seed": 500,
                }
            ]
            cfg["scenes"][0]["chunks"] = build_subdivided_chunks(cfg["scenes"][0], 2, by_duration=False)
            self.assertIsNone(cfg["scenes"][0]["chunks"][0].get("seed"))
            cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

            rendered_chunks: list[str] = []
            orig_strip = sc_mod.strip_overlap_with_pin

            def _spy_strip(ff, raw_clip, *a, **kw):
                rendered_chunks.append(raw_clip.name)
                return orig_strip(ff, raw_clip, *a, **kw)

            def _run_queue() -> list[str]:
                rendered_chunks.clear()
                ctx_i = ProjectContext(cfg_path)
                state_i = ctx_i.load_state_hashes()
                with mock.patch.object(sc_mod, "strip_overlap_with_pin", side_effect=_spy_strip):
                    run_stage2_scenes(ctx_i, LazyWgpSession(ctx_i), state_i, [], set(), dummy_render=True, no_stitch=True)
                return list(rendered_chunks)

            # Initial render -> renders c01 + c02
            init_r = _run_queue()
            self.assertEqual(len(init_r), 2, f"Expected 2 initial chunks rendered, got {init_r}")

            # 1) Inherited scene prompt edit -> re-renders both c01 & c02
            d = json.loads(cfg_path.read_text(encoding="utf-8"))
            d["scenes"][0]["prompt"] = "Fast dolly toward @hero turning left."
            cfg_path.write_text(json.dumps(d, indent=2), encoding="utf-8")
            self.assertEqual(len(_run_queue()), 2, "Edited inherited scene prompt must re-render both chunks")

            # 2) Scene seed edit on subdivided chunks -> re-renders both c01 & c02
            d = json.loads(cfg_path.read_text(encoding="utf-8"))
            d["scenes"][0]["seed"] = 999
            cfg_path.write_text(json.dumps(d, indent=2), encoding="utf-8")
            self.assertEqual(len(_run_queue()), 2, "Edited scene seed must re-render subdivided chunks")

            # Lock explicit per-chunk prompts & seeds (S09/S14 pattern) for subsequent scene-wide edits
            d = json.loads(cfg_path.read_text(encoding="utf-8"))
            d["scenes"][0]["chunks"][0]["prompt"] = "Beat one @hero enters."
            d["scenes"][0]["chunks"][0]["seed"] = 701
            d["scenes"][0]["chunks"][1]["prompt"] = "Beat two @hero exits."
            d["scenes"][0]["chunks"][1]["seed"] = 702
            cfg_path.write_text(json.dumps(d, indent=2), encoding="utf-8")
            self.assertEqual(len(_run_queue()), 2)

            # 3) Negative prompt edit -> re-renders even with explicit per-chunk prompts/seeds
            d = json.loads(cfg_path.read_text(encoding="utf-8"))
            d["scenes"][0]["negative_prompt"] = "glowing eyes, distortion"
            cfg_path.write_text(json.dumps(d, indent=2), encoding="utf-8")
            self.assertEqual(len(_run_queue()), 2, "Edited negative_prompt must re-render both chunks")

            # 4) Stage 2 filters edit (film_grain_intensity) -> re-renders both chunks
            d = json.loads(cfg_path.read_text(encoding="utf-8"))
            d["scenes"][0]["filters"]["film_grain_intensity"] = 0.4
            cfg_path.write_text(json.dumps(d, indent=2), encoding="utf-8")
            self.assertEqual(len(_run_queue()), 2, "Edited Stage 2 film_grain filter must re-render both chunks")

            # 5) Renderer sampling steps edit -> re-renders both chunks
            prof = json.loads((pdir / "model_profiles.json").read_text(encoding="utf-8"))
            vr9 = prof["video_renderers"]["9"]
            vr9["num_inference_steps"] = int(vr9.get("num_inference_steps", 8)) + 4
            (pdir / "model_profiles.json").write_text(json.dumps(prof, indent=2), encoding="utf-8")
            self.assertEqual(len(_run_queue()), 2, "Edited renderer steps must re-render both chunks")

            # 6) @hero Character Studio description edit -> re-renders both chunks mentioning @hero
            d = json.loads(cfg_path.read_text(encoding="utf-8"))
            d["characters"]["hero"]["looks"]["main"]["description"] = "wearing battle-scarred chrome armor"
            cfg_path.write_text(json.dumps(d, indent=2), encoding="utf-8")
            self.assertEqual(len(_run_queue()), 2, "Edited @character look must re-render chunks using @hero")

            # 7) Ref image bytes edited on disk -> invalidates chunk hash even with same path/prompt
            cdir = pdir / "work" / "renders" / "chunks" / "S01"
            cstate_before = json.loads((cdir / "chunk_state.json").read_text(encoding="utf-8"))
            time.sleep(0.05)
            _make_jpg(self.ffmpeg, ref_img, color="crimson", size="400x224")
            self.assertEqual(len(_run_queue()), 2, "Edited ref image file must re-render both chunks")
            cstate_after = json.loads((cdir / "chunk_state.json").read_text(encoding="utf-8"))
            self.assertNotEqual(cstate_before["chunks"]["c01"]["hash"], cstate_after["chunks"]["c01"]["hash"])

            # 8) Edit ONLY c02 prompt -> c01 MUST skip, ONLY c02 renders!
            c01_mp4 = cdir / "S01_solo_832x480__c01.mp4"
            c01_mt = c01_mp4.stat().st_mtime_ns
            time.sleep(0.05)
            d = json.loads(cfg_path.read_text(encoding="utf-8"))
            d["scenes"][0]["chunks"][1]["prompt"] = "Beat two @hero runs!"
            cfg_path.write_text(json.dumps(d, indent=2), encoding="utf-8")
            only_c02 = _run_queue()
            self.assertEqual(len(only_c02), 1, f"Editing c02 only should skip c01 and render 1 chunk, got {only_c02}")
            self.assertIn("__c02", only_c02[0])
            self.assertEqual(c01_mp4.stat().st_mtime_ns, c01_mt)

    def test_16_seamless_chain_live_override_banners_and_reroll_sync(self):
        """UI helper warns when custom chunk prompts override Scene Prompt, allows clearing them,
        and keeps chunk seeds synced when rerolling Scene Seed."""
        import shutil
        if not shutil.which("node"):
            self.skipTest("node not installed")
        node_script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const elems = {};
function mkEl(id) {
  const listeners = {};
  const el = {
    id, value: "", textContent: "", innerHTML: "", disabled: false,
    style: { cssText: "", display: "none" },
    className: "",
    children: [],
    dataset: {},
    classList: { contains: () => false, add: () => {}, remove: () => {} },
    addEventListener: (ev, fn) => { (listeners[ev] = listeners[ev] || []).push(fn); },
    dispatchEvent: (ev) => { (listeners[ev.type] || []).forEach((fn) => fn(ev)); },
    click: () => { (listeners["click"] || []).forEach((fn) => fn({ target: el })); },
    insertAdjacentElement: (_pos, child) => { elems[child.id] = child; },
    appendChild: (child) => { el.children.push(child); elems[child.id] = child; },
    append: (...kids) => { kids.forEach((k) => { if (k && typeof k === "object") { el.children.push(k); if (k.id) elems[k.id] = k; } }); },
    querySelectorAll: () => [],
    querySelector: () => null,
    closest: () => null,
  };
  elems[id] = el;
  return el;
}

["singlePromptGroup", "scenePrompt", "singleSeedGroup", "sceneSeed", "btnRandomSeed", "seamlessChainHost"].forEach(mkEl);

let dirtyCount = 0, redrawCount = 0, panelRenderCount = 0, toastMsg = "";
const sc = {
  id: "S14", start: 92.6, end: 99.75, seed: 56185, prompt: "Scene main @robot",
  chunks: [
    { id: "c01", start_offset: 0, end_offset: 3.58, seed: 78141, prompt: "Old c01 text" },
    { id: "c02", start_offset: 3.58, end_offset: 7.15, seed: 78142, prompt: "Old c02 text" },
  ],
};

const ctx = {
  console, setTimeout, clearTimeout, queueMicrotask,
  document: {
    getElementById: (id) => elems[id] || null,
    createElement: (tag) => mkEl(`${tag}_${Math.random()}`),
    querySelector: () => null,
    querySelectorAll: () => [],
  },
  state: { currentSlug: "proj", selectedSceneIdx: 0, projectData: { scenes: [sc] }, renderQueue: [] },
  markProjectDirty: () => { dirtyCount++; },
  redrawTimeline: () => { redrawCount++; },
  recordHistorySnapshot: () => {},
  setInspectorSubtab: () => {},
  showToast: (m) => { toastMsg = m; },
  renderSeamlessChainPanel: (s) => { panelRenderCount++; ctx.syncChunkOverrideHints(s); },
  _seamlessChainBridge: {},
};
ctx.window = ctx; ctx.global = ctx;
// Simulate scene_inspector.js updating sc.seed when btnRandomSeed is clicked
elems.btnRandomSeed.addEventListener("click", () => { sc.seed = 42000; });

vm.createContext(ctx);
vm.runInContext(fs.readFileSync("work/ui/static/js/seamless_chain_live.js", "utf8"), ctx);

ctx.syncChunkOverrideHints(sc);
const pBanner = elems.scenePromptChunkOverrideBanner;
assert.ok(pBanner && pBanner.style.display === "flex", "Prompt override banner must show when chunks override prompt");
assert.ok(pBanner.children[0].textContent.includes("C01, C02"), "Banner must list overriding chunk IDs");
const sBanner = elems.sceneSeedChunkSyncBanner;
assert.ok(sBanner && sBanner.style.display === "flex", "Seed sync banner must show when chunk seeds differ");

// Click "Use Scene Prompt" button -> clears chunk prompt overrides
const btnClear = pBanner.children[1].children[1];
btnClear.click();
assert.strictEqual(sc.chunks[0].prompt, "");
assert.strictEqual(sc.chunks[1].prompt, "");
assert.strictEqual(pBanner.style.display, "none");

// Click btnRandomSeed -> microtask syncs chunk seeds from new sc.seed (42000, 42001)
elems.btnRandomSeed.click();
setTimeout(() => {
  assert.strictEqual(sc.chunks[0].seed, 42000);
  assert.strictEqual(sc.chunks[1].seed, 42001);
  assert.ok(toastMsg.includes("42000") || toastMsg.includes("chunk seeds"));
  console.log("LIVE_OVERRIDE_BANNERS_OK");
}, 20);
"""
        res = subprocess.run(["node", "-e", node_script], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"Node VM failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
        self.assertIn("LIVE_OVERRIDE_BANNERS_OK", res.stdout)

    def test_17_cross_engine_chunk_status_and_legacy_file_isolation(self):
        """Concurrent chunked (Remote) + unchunked (Local) jobs never bleed chunk tags or legacy engine_status fields."""
        node_script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const elems = {};
const mkEl = (id) => {
  if (!elems[id]) elems[id] = { id, style: {}, className: "", textContent: "", innerHTML: "", dataset: {}, children: [], classList: { add() {}, remove() {}, toggle() {}, contains: () => false }, appendChild(c) { this.children.push(c); }, querySelector: () => null, querySelectorAll: () => [], addEventListener() {} };
  return elems[id];
};
["btnRenderAll", "multiEngineActiveLanes"].forEach(mkEl);

const ctx = {
  console, setTimeout, clearTimeout,
  document: { getElementById: (id) => elems[id] || null, createElement: (t) => mkEl(`${t}_${Math.random()}`), querySelector: () => null, querySelectorAll: () => [] },
  ENGINES: ["local", "remote_wgp", "fal", "minimax"],
  ENGINE_META: { local: { label: "Local GPU", short: "Local", bg: "", color: "" }, remote_wgp: { label: "Remote GPU", short: "Remote", bg: "", color: "" }, fal: { label: "fal", short: "fal", bg: "", color: "" }, minimax: { label: "MiniMax", short: "MiniMax", bg: "", color: "" } },
  escapeHtml: (s) => String(s ?? ""),
  state: {
    currentSlug: "proj",
    renderStatus: { current_project: "proj", running: true },
    projectData: {
      scenes: [
        { id: "S15", start: 0, end: 10, chunks: [{ id: "c01", start_offset: 0, end_offset: 5 }, { id: "c02", start_offset: 5, end_offset: 10 }] },
        { id: "S32a", start: 10, end: 18 },
      ],
    },
    renderQueue: [
      {
        idx: 1, scene_id: "S15", filename: "S15_silent_1920x1088.mp4", output_filename: "S15_silent_1920x1088",
        backend: "remote_wgp", status: "rendering", reason: "FORCED (c01 1/2)", chunk_count: 2,
        chunks_progress: [{ id: "c01", status: "rendering", pct: 40 }, { id: "c02", status: "pending" }],
      },
      {
        idx: 2, scene_id: "S32a", filename: "S32a_solo_1920x1088.mp4", output_filename: "S32a_solo_1920x1088",
        backend: "local", status: "rendering", reason: "MISSING FILE (TARGETED)",
      },
    ],
    _activeEngineJobs: new Map([
      ["local:S32a_solo_1920x1088.mp4", { key: "local:S32a_solo_1920x1088.mp4", backend: "local", stem: "S32a_solo_1920x1088", filename: "S32a_solo_1920x1088.mp4", running: true, pct: 68, step: 6, total_steps: 8, raw_phase: "Denoising" }],
    ]),
  },
  _seamlessChainBridge: {},
};
ctx.window = ctx; ctx.global = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync("work/ui/static/js/seamless_chain_live.js", "utf8"), ctx);
vm.runInContext(fs.readFileSync("work/ui/static/js/queue_engines.js", "utf8"), ctx);

const localSlot = { backend: "local", filename: "S32a_solo_1920x1088.mp4", output_filename: "S32a_solo_1920x1088", reason: "MISSING FILE (TARGETED)" };
assert.strictEqual(ctx.renderLaneChunkBadge(localSlot), "", "Unchunked Local S32a must not inherit Remote S15 chunk badge");
assert.strictEqual(ctx.formatChunkPhasePrefix(localSlot), "", "Unchunked Local S32a must not inherit Remote S15 Chunk 1/2 prefix");

// Even with a stale pre-deletion reason on S32a, unchunked scene + unchunked queue row suppress chunk badges
const staleSlot = { backend: "local", filename: "S32a_solo_1920x1088.mp4", output_filename: "S32a_solo_1920x1088", reason: "MISSING (c01 1/2)" };
assert.strictEqual(ctx.renderLaneChunkBadge(staleSlot), "");
assert.strictEqual(ctx.formatChunkPhasePrefix(staleSlot), "");

// Remote S15 keeps its own chunk badge & prefix
const remoteSlot = { backend: "remote_wgp", filename: "S15_silent_1920x1088.mp4", output_filename: "S15_silent_1920x1088" };
assert.ok(ctx.renderLaneChunkBadge(remoteSlot).includes("c01 1/2"));
assert.strictEqual(ctx.formatChunkPhasePrefix(remoteSlot), "Chunk 1/2 (C01) • ");

// SSE progress / done for S32a must not clobber S15 chunk progress
ctx.syncSeamlessChainLive({ filename: "S32a_solo_1920x1088.mp4", pct: 68, step: 6, total_steps: 8, raw_phase: "Denoising" }, "[QUEUE_PROGRESS]");
ctx.syncSeamlessChainLive({ filename: "S32a_solo_1920x1088.mp4", elapsed: 12 }, "[QUEUE_DONE]");
assert.strictEqual(ctx.state.renderQueue[0].chunks_progress[0].pct, 40);
assert.strictEqual(ctx.state.renderQueue[0].chunks_progress[0].status, "rendering");

// promoteActiveRenderTaskFromState matches nextSlot by exact filename instead of earlier rendering S15
assert.strictEqual(ctx.promoteActiveRenderTaskFromState("S15_silent_1920x1088.mp4"), true);
assert.strictEqual(ctx.state.activeRenderTask.filename, "S32a_solo_1920x1088.mp4");
assert.strictEqual(ctx.state.activeRenderTask.reason, "MISSING FILE (TARGETED)");
console.log("CROSS_ENGINE_CHUNK_ISOLATION_OK");
"""
        res = subprocess.run(["node", "-e", node_script], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"Node VM failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
        self.assertIn("CROSS_ENGINE_CHUNK_ISOLATION_OK", res.stdout)

        # Also verify backend legacy engine_status.json never cross-merges fields across backends/tasks
        from pipeline.wgp_bridge import write_engine_status
        with tempfile.TemporaryDirectory() as tmp:
            _, cfg_path = self._build_proj(Path(tmp), slug="status_iso")
            ctx = ProjectContext(cfg_path)
            write_engine_status(
                ctx,
                {"state": "rendering", "filename": "S32a_solo_1920x1088.mp4", "output_filename": "S32a_solo_1920x1088", "reason": "MISSING FILE (TARGETED)", "frames": 294},
                merge=False,
                backend="local",
                task_stem="S32a_solo_1920x1088",
            )
            write_engine_status(
                ctx,
                {"filename": "S15_silent_1920x1088.mp4", "phase": "downloading", "pct": 98.0},
                merge=True,
                backend="remote_wgp",
                task_stem="S15_silent_1920x1088",
            )
            leg = json.loads((ctx.jobs_dir / "engine_status.json").read_text(encoding="utf-8"))
            self.assertEqual(leg.get("backend"), "remote_wgp")
            self.assertEqual(leg.get("filename"), "S15_silent_1920x1088.mp4")
            self.assertNotIn("output_filename", leg)
            self.assertNotIn("frames", leg)

            import types, threading
            from ui import server as ui_server, server_engines
            (ctx.jobs_dir / "engine_status.json").write_text(json.dumps({"state": "rendering", "backend": "remote_wgp", "filename": "S15_silent_1920x1088.mp4", "output_filename": "S32a_solo_1920x1088", "updated_at": time.time()}), encoding="utf-8")
            srv_mock = types.SimpleNamespace(
                PROJECTS_DIR=Path(tmp),
                render_lock=threading.RLock(),
                render_status={"running": True, "current_project": "status_iso"},
                log_history=[],
                queue_worker_active=False,
                enabled_engines={"local": True, "remote_wgp": False, "fal": False, "minimax": False},
                max_parallel={"local": 1, "remote_wgp": 1, "fal": 1, "minimax": 1},
                engine_slots={"local": {"local#1": {"slot_id": "local#1", "slot_seq": 1, "running": True, "filename": "S32a_solo_1920x1088.mp4", "output_filename": "S32a_solo_1920x1088", "started_at": time.time() - 5.0, "project": "status_iso"}}, "remote_wgp": {}, "fal": {}, "minimax": {}},
                engine_workers={},
                render_daemon_url="",
                read_project_engine_status=lambda slug: json.loads((ctx.jobs_dir / "engine_status.json").read_text(encoding="utf-8")) if slug == "status_iso" else None,
            )
            write_engine_status(ctx, {"state": "rendering", "filename": "S32a_solo_1920x1088.mp4", "output_filename": "S32a_solo_1920x1088", "reason": "MISSING FILE (TARGETED)", "frames": 294}, merge=False, backend="local", task_stem="S32a_solo_1920x1088")
            agg = server_engines.get_multi_engine_render_status(srv_mock)
            self.assertEqual(agg["engine_status"]["filename"], "S32a_solo_1920x1088.mp4")
            self.assertEqual(agg["engine_status"]["backend"], "local")

    def test_18_scene_and_chunk_staleness_ref_audit(self):
        """Audits Ref2VA @character + sc/ch.image_refs, chunk anchors/refs on disk, settings diffs, and JS sync."""
        import os, shutil
        from pipeline.seam_pipeline import compute_chunk_step_params

        with tempfile.TemporaryDirectory() as tmp:
            pdir, cfg_path = self._build_proj(Path(tmp), slug="ref_audit_proj")
            _make_jpg(self.ffmpeg, pdir / "work" / "characters" / "robot_ref.jpg", color="silver")
            _make_jpg(self.ffmpeg, pdir / "work" / "anchors" / "A12b_glow.jpg", color="gold")
            _make_jpg(self.ffmpeg, pdir / "work" / "anchors" / "A13_dynamo.jpg", color="purple")
            _make_jpg(self.ffmpeg, pdir / "work" / "anchors" / "A14_extra.jpg", color="orange")

            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg["characters"] = {
                "robot": {
                    "id": "robot", "name": "Robot", "kind": "character", "tag": "@robot",
                    "default_look": "rust", "physical_traits": "retro chrome robot",
                    "looks": {"rust": {"tag": "@robot", "description": "weathered metal", "image_refs": ["work/characters/robot_ref.jpg"]}},
                }
            }
            cfg["scenes"] = [
                {
                    "id": "S01", "start": 0.0, "end": 8.0, "mode": "solo", "stem": "male",
                    "anchor": "A01_start.jpg", "renderer": 9, "seed": 500,
                    "prompt": "@robot performs on stage",
                    "chunks": [
                        {"id": "c01", "start_offset": 0.0, "end_offset": 4.0, "prompt": "@robot sings verse", "seed": 501, "anchor_end": "A02_end.jpg"},
                        {"id": "c02", "start_offset": 4.0, "end_offset": 8.0, "prompt": "Close-up @robot chorus", "seed": 502},
                    ],
                },
                {
                    "id": "S02", "start": 8.0, "end": 14.0, "mode": "solo", "stem": "male",
                    "anchor": "A01_start.jpg", "renderer": 9, "seed": 600,
                    "prompt": "@robot walks across floor",
                    "chunks": [
                        {"id": "c01", "start_offset": 0.0, "end_offset": 3.0, "prompt": "Close-up piston gears", "seed": 601},
                        {"id": "c02", "start_offset": 3.0, "end_offset": 6.0, "prompt": "Sparks flying off hull", "seed": 602},
                    ],
                },
            ]
            cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

            ctx0 = ProjectContext(cfg_path)
            run_stage2_scenes(ctx0, LazyWgpSession(ctx0), ctx0.load_state_hashes(), ["ALL"], set(), dummy_render=True, no_stitch=True)

            with mock.patch.object(server, "PROJECTS_DIR", pdir.parent):
                q0 = server.compute_fast_project_queue("ref_audit_proj", force_recheck=True)
                self.assertEqual([x["status"] for x in q0 if x["scene_id"] in ("S01", "S02")], ["completed", "completed"])

                # A) S09/S32a pattern: @robot + explicit sc["image_refs"] WITHOUT <imageN>
                cfg1 = json.loads(cfg_path.read_text(encoding="utf-8"))
                cfg1["scenes"][0]["image_refs"] = ["work/anchors/A12b_glow.jpg"]
                cfg_path.write_text(json.dumps(cfg1, indent=2), encoding="utf-8")

                ctx1 = ProjectContext(cfg_path)
                h0 = compute_project_task_hashes(ctx0)
                h1 = compute_project_task_hashes(ctx1)
                self.assertNotEqual(h0["S01_solo_832x480"][0], h1["S01_solo_832x480"][0])
                self.assertEqual(h0["S02_solo_832x480"][0], h1["S02_solo_832x480"][0])

                vr_s01 = ctx1.resolve_video_renderer(ctx1.scenes[0])[1]
                t_s01 = ctx1.make_video_task(
                    output_filename="S01_solo_832x480", prompt=ctx1.scenes[0]["prompt"], video_length=124, seed=500,
                    image_start=pdir / "work" / "anchors" / "A01_start.jpg", audio_path=pdir / "audio" / "male.wav",
                    rspec=vr_s01, sc=ctx1.scenes[0],
                )
                self.assertTrue(any("robot_ref.jpg" in p for p in t_s01.get("image_refs", [])))
                self.assertTrue(any("A12b_glow.jpg" in p for p in t_s01.get("image_refs", [])))
                self.assertIn("<Picture 3>", t_s01["prompt"])

                q1 = server.compute_fast_project_queue("ref_audit_proj", force_recheck=True)
                q1_map = {x["scene_id"]: x for x in q1 if x.get("stage") != "anchor"}
                self.assertEqual(q1_map["S01"]["status"], "queued")
                self.assertTrue(all(cp["status"] == "pending" for cp in q1_map["S01"]["chunks_progress"]))
                self.assertEqual(q1_map["S02"]["status"], "completed")

                pl_s01 = server_chain._scene_chunks_payload(ctx1, "ref_audit_proj", ctx1.scenes[0])
                self.assertTrue(all(not c["rendered"] for c in pl_s01["chunks"]))

                run_stage2_scenes(ctx1, LazyWgpSession(ctx1), ctx1.load_state_hashes(), [], set(), dummy_render=True, no_stitch=True)
                self.assertEqual(server.compute_fast_project_queue("ref_audit_proj", force_recheck=True)[0]["status"], "completed")

                # B) S14 pattern: custom chunk prompts without @tag / <imageN> + sc.image_refs & ch.image_refs
                cfg2 = json.loads(cfg_path.read_text(encoding="utf-8"))
                cfg2["scenes"][1]["image_refs"] = ["work/anchors/A13_dynamo.jpg"]
                cfg_path.write_text(json.dumps(cfg2, indent=2), encoding="utf-8")
                ctx2 = ProjectContext(cfg_path)
                q2 = {x["scene_id"]: x for x in server.compute_fast_project_queue("ref_audit_proj", force_recheck=True)}
                self.assertEqual(q2["S02"]["status"], "queued")
                self.assertTrue(all(not c["rendered"] for c in server_chain._scene_chunks_payload(ctx2, "ref_audit_proj", ctx2.scenes[1])["chunks"]))
                prm_c01 = compute_chunk_step_params(
                    ctx2, ctx2.scenes[1], ctx2.scenes[1]["chunks"][0], 1, 2, vr_s01, 24.0, 0.0, 0.0, 8.0, 600, "male", "",
                    ctx2.scenes[1]["prompt"], pdir / "work" / "anchors" / "A01_start.jpg", None, 18, False,
                )
                t_c01 = ctx2.make_video_task(
                    output_filename="S02_solo_832x480__c01", prompt=prm_c01["c_prompt"], video_length=prm_c01["v_frames"], seed=601,
                    image_start=prm_c01["ch_start"], audio_path=pdir / "audio" / "male.wav", rspec=vr_s01,
                    image_refs=prm_c01["c_refs"], sc=ctx2.scenes[1], ch=ctx2.scenes[1]["chunks"][0],
                )
                self.assertTrue(any("A13_dynamo.jpg" in p for p in t_c01.get("image_refs", [])))

                run_stage2_scenes(ctx2, LazyWgpSession(ctx2), ctx2.load_state_hashes(), [], set(), dummy_render=True, no_stitch=True)
                cfg2b = json.loads(cfg_path.read_text(encoding="utf-8"))
                cfg2b["scenes"][1]["chunks"][1]["image_refs"] = ["work/anchors/A14_extra.jpg"]
                cfg_path.write_text(json.dumps(cfg2b, indent=2), encoding="utf-8")
                ctx2b = ProjectContext(cfg_path)
                pl_s02b = server_chain._scene_chunks_payload(ctx2b, "ref_audit_proj", ctx2b.scenes[1])
                self.assertTrue(pl_s02b["chunks"][0]["rendered"])
                self.assertFalse(pl_s02b["chunks"][1]["rendered"])

                # C) Ref mtime newer on disk, Chunk anchor_end mtime + hash-only edit, & custom_settings diff
                run_stage2_scenes(ctx2b, LazyWgpSession(ctx2b), ctx2b.load_state_hashes(), [], set(), dummy_render=True, no_stitch=True)
                ref_p = pdir / "work" / "characters" / "robot_ref.jpg"
                mp4_s01 = pdir / "work" / "renders" / "S01_solo_832x480.mp4"
                old_t = mp4_s01.stat().st_mtime - 5.0
                os.utime(mp4_s01, (old_t, old_t))
                for cp_f in (pdir / "work" / "renders" / "chunks" / "S01").glob("*.mp4"):
                    os.utime(cp_f, (old_t, old_t))
                _make_jpg(self.ffmpeg, ref_p, color="lime")
                q3 = {x["scene_id"]: x for x in server.compute_fast_project_queue("ref_audit_proj", force_recheck=True)}
                self.assertEqual(q3["S01"]["status"], "queued")
                self.assertIn("REF robot_ref.jpg NEWER ON DISK", q3["S01"]["reason"])
                self.assertTrue(all(not c["rendered"] for c in server_chain._scene_chunks_payload(ctx2b, "ref_audit_proj", ctx2b.scenes[0])["chunks"]))
                run_stage2_scenes(ctx2b, LazyWgpSession(ctx2b), ctx2b.load_state_hashes(), [], set(), dummy_render=True, no_stitch=True)

                end_a = pdir / "work" / "anchors" / "A02_end.jpg"
                _make_jpg(self.ffmpeg, end_a, color="crimson")
                back_t = mp4_s01.stat().st_mtime - 2.0
                os.utime(end_a, (back_t, back_t))
                q4 = {x["scene_id"]: x for x in server.compute_fast_project_queue("ref_audit_proj", force_recheck=True)}
                self.assertEqual(q4["S01"]["status"], "queued")
                self.assertIn("ANCHOR A02 EDITED", q4["S01"]["reason"])
                self.assertTrue(all(not c["rendered"] for c in server_chain._scene_chunks_payload(ctx2b, "ref_audit_proj", ctx2b.scenes[0])["chunks"]))
                run_stage2_scenes(ctx2b, LazyWgpSession(ctx2b), ctx2b.load_state_hashes(), [], set(), dummy_render=True, no_stitch=True)

                cfg3 = json.loads(cfg_path.read_text(encoding="utf-8"))
                cfg3.setdefault("models", {})["video_shared_settings"] = {"skip_steps_multiplier": 0.25}
                cfg_path.write_text(json.dumps(cfg3, indent=2), encoding="utf-8")
                q5 = {x["scene_id"]: x for x in server.compute_fast_project_queue("ref_audit_proj", force_recheck=True)}
                self.assertEqual(q5["S01"]["status"], "queued")
                self.assertIn("RENDER SETTINGS CHANGED: skip_steps_multiplier", q5["S01"]["reason"])

        if shutil.which("node"):
            node_js = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const mkEl = (id) => ({ id, style: {}, className: "", textContent: "", innerHTML: "", dataset: {}, children: [], value: "", _cls: new Set(), classList: { add(...c) { c.forEach((x) => this._cls?.add(x)); }, remove(...c) { c.forEach((x) => this._cls?.delete(x)); }, toggle(c, v) { if (v) this._s.add(c); else this._s.delete(c); }, contains(c) { return this._s.has(c); } }, querySelectorAll: () => [], querySelector: () => null, addEventListener() {} });
const host = mkEl("seamlessChainHost");
host.querySelector = (sel) => sel === "[data-chunk-card]" ? card : (sel === `[data-chunk-card="c01"]` ? card : null);
const pill = mkEl("pill");
const card = { dataset: { chunkCard: "c01" }, _s: new Set(["rendered"]), classList: { toggle(c, v) { if (v) card._s.add(c); else card._s.delete(c); }, contains: (c) => card._s.has(c) }, querySelector: (sel) => sel.includes("pill") ? pill : null };
host.querySelectorAll = (sel) => sel === "[data-chunk-card]" ? [card] : [];
const refTray = mkEl("refTraySingle");
let fetchCalls = 0;
const sc = { id: "S09", start: 0, end: 8, renderer: 9, prompt: "@robot stands", image_refs: ["work/anchors/A12b.jpg"], chunks: [{ id: "c01", start_offset: 0, end_offset: 4, prompt: "" }] };
const ctx = {
  console, setTimeout, clearTimeout,
  fetch: async () => ({ ok: false, json: async () => ({}) }),
  document: { body: { appendChild() {} }, addEventListener() {}, getElementById: (id) => ({ seamlessChainHost: host, refTraySingle: refTray }[id] || null), createElement: () => mkEl("d"), querySelector: () => null, querySelectorAll: () => [] },
  escapeHtml: (s) => String(s ?? ""),
  isTwoPassScene: () => false,
  state: {
    currentSlug: "proj", selectedSceneIdx: 0,
    projectData: { scenes: [sc], models: { default_video_renderer: 9 } },
    renderQueue: [{ scene_id: "S09", status: "queued", chunks_progress: [{ id: "c01", status: "pending" }] }],
    charactersData: { robot: { id: "robot", name: "Robot", kind: "character", tag: "@robot", default_look: "d", looks: { d: { tag: "@robot", image_refs: ["work/characters/r.jpg"] } } } },
    models: { video_renderers: { "9": { model_type: "minimax_h3_ref2va_pruned_ptd_refasymopd", supports_image_refs: true } } },
  },
  _seamlessChainBridge: { findQueueItem: () => ctx.state.renderQueue[0], applyStatusesToDom: () => { card.classList.toggle("rendered", false); }, fetchChunkStatus: () => { fetchCalls++; } },
};
ctx.window = ctx; ctx.global = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync("work/ui/static/js/seamless_chain_live.js", "utf8"), ctx);
vm.runInContext(fs.readFileSync("work/ui/static/js/characters_studio.js", "utf8"), ctx);
ctx.syncSeamlessChainLive({}, "load");
assert.strictEqual(fetchCalls, 1, "pending queue flip must trigger fetchChunkStatus even if card was rendered");
ctx.updatePromptReferenceTray(sc);
assert.ok(refTray.innerHTML.includes("@robot") && refTray.innerHTML.includes("A12b.jpg"), "tray must list both @robot and explicit image_refs");
assert.ok(refTray.innerHTML.includes("2/9 Image Slots"), "tray must count explicit image_refs in slot total");
console.log("JS_STALENESS_TRAY_SYNC_OK");
"""
            nres = subprocess.run(["node", "-e", node_js], capture_output=True, text=True)
            self.assertEqual(nres.returncode, 0, f"Node check failed:\n{nres.stdout}\n{nres.stderr}")
            self.assertIn("JS_STALENESS_TRAY_SYNC_OK", nres.stdout)

    def test_18_chunk_completion_never_triggers_master_stitch_and_stitch_attribution(self):
        """Intermediate chunk renders must never trigger master restitching; chunk UI passes --no-stitch;
        completed scenes attribute master restitches cleanly."""
        import io
        import shutil
        from ui import server, server_chain, server_engines, server_workers

        with tempfile.TemporaryDirectory() as tmp:
            troot = Path(tmp)
            pdir = troot / "stitch_guard_proj"
            renders = pdir / "work" / "renders"
            chunks_s01 = renders / "chunks" / "S01"
            jobs = pdir / "work" / "jobs"
            for d in (chunks_s01, jobs):
                d.mkdir(parents=True, exist_ok=True)
            cfg_p = pdir / "stitch_guard_proj.json"
            cfg_p.write_text(json.dumps({
                "project": {"name": "SG"},
                "scenes": [{"id": "S01", "start": 0.0, "end": 8.0, "mode": "solo", "chunks": [{"id": "c01", "start_offset": 0.0, "end_offset": 4.0}, {"id": "c02", "start_offset": 4.0, "end_offset": 8.0}]}],
            }), encoding="utf-8")

            # 1. is_scene_chunk_chain_in_progress tracks chunk_state.json in_progress cleanly
            cstate_p = chunks_s01 / "chunk_state.json"
            self.assertFalse(server_workers.is_scene_chunk_chain_in_progress(pdir, "S01_solo_1280x720", "S01"))
            cstate_p.write_text(json.dumps({"in_progress": True, "chunks": {"c01": {}}}), encoding="utf-8")
            self.assertTrue(server_workers.is_scene_chunk_chain_in_progress(pdir, "S01_solo_1280x720", "S01"))
            cstate_p.write_text(json.dumps({"in_progress": False, "chunks": {"c01": {}, "c02": {}}}), encoding="utf-8")
            self.assertFalse(server_workers.is_scene_chunk_chain_in_progress(pdir, "S01_solo_1280x720", "S01"))

            # 2. /chunks/render passes --no-stitch and skips stitch if chunk chain stayed in_progress
            exec_calls = []
            stitch_calls = []
            logs = []

            class _FakeHandler:
                def __init__(self):
                    self.status = 200
                    self.payload = None
                def send_json(self, p, status=200):
                    self.status, self.payload = status, p
                def send_error_json(self, m, status=400):
                    self.status, self.payload = status, {"error": m}

            def _fake_exec(args_list, _slug, **_kw):
                exec_calls.append(list(args_list))
                cstate_p.write_text(json.dumps({"in_progress": True}), encoding="utf-8")
                return 0

            orig_pdir = server.PROJECTS_DIR
            orig_busy = getattr(server, "local_adhoc_busy", False)
            try:
                server.PROJECTS_DIR = troot
                server.local_adhoc_busy = False
                server.engine_workers["local"]["running"] = False
                h = _FakeHandler()
                with mock.patch.object(server, "execute_single_render", side_effect=_fake_exec), \
                     mock.patch.object(server, "compute_fast_project_queue", return_value=[]), \
                     mock.patch.object(server, "broadcast_log", side_effect=logs.append), \
                     mock.patch.object(server_engines, "_schedule_stitch", side_effect=lambda *_a: stitch_calls.append(_a)):
                    ok = server_chain.handle_chain_post(
                        h, server, "/api/project/stitch_guard_proj/scene/S01/chunks/render",
                        {"from_chunk_id": "c01"}, lambda *_a: (pdir, cfg_p),
                    )
                    self.assertTrue(ok)
                    self.assertEqual(h.status, 200)
                    for _ in range(40):
                        if exec_calls and not getattr(server, "local_adhoc_busy", False):
                            break
                        time.sleep(0.02)
                self.assertEqual(len(exec_calls), 1)
                self.assertIn("--no-stitch", exec_calls[0])
                self.assertEqual(stitch_calls, [], "Incomplete chunk_state in_progress=True must block master stitch")

                # When chunk chain completes cleanly (in_progress=False), background stitch schedules with trigger label
                exec_calls.clear()
                def _fake_exec_done(args_list, _slug, **_kw):
                    exec_calls.append(list(args_list))
                    cstate_p.write_text(json.dumps({"in_progress": False}), encoding="utf-8")
                    return 0

                with mock.patch.object(server, "execute_single_render", side_effect=_fake_exec_done), \
                     mock.patch.object(server, "compute_fast_project_queue", return_value=[]), \
                     mock.patch.object(server, "broadcast_log", side_effect=logs.append), \
                     mock.patch.object(server_engines, "_schedule_stitch", side_effect=lambda srv, _c, s: stitch_calls.append((s, getattr(srv, "_pending_stitch_trigger", "")))):
                    server_chain.handle_chain_post(
                        h, server, "/api/project/stitch_guard_proj/scene/S01/chunks/render",
                        {"from_chunk_id": "c01"}, lambda *_a: (pdir, cfg_p),
                    )
                    for _ in range(40):
                        if stitch_calls:
                            break
                        time.sleep(0.02)
                self.assertEqual(stitch_calls, [("stitch_guard_proj", "S01_solo_1344x768.mp4")])
            finally:
                server.PROJECTS_DIR = orig_pdir
                server.local_adhoc_busy = orig_busy
                server.engine_workers["local"]["running"] = False

            # 3. run_stitch_worker includes scene trigger attribution in [MASTER_STITCH_START] and log output
            st_logs = []

            class _FakeStitchProc:
                def __init__(self):
                    self.stdout = io.StringIO('[MASTER_STITCH_PROGRESS] {"pct": 50, "phase": "Muxing"}\n[Stitch] [Progressive Master Updated] -> out.mp4\n')
                    self.returncode = 0
                def wait(self, timeout=None):
                    return 0

            server._pending_stitch_trigger = "S28_solo_1280x720.mp4"
            with mock.patch.object(server, "broadcast_log", side_effect=st_logs.append), \
                 mock.patch.object(subprocess, "Popen", return_value=_FakeStitchProc()):
                self.assertTrue(server_workers.run_stitch_worker(str(cfg_p), "stitch_guard_proj"))
            self.assertTrue(any('"trigger": "S28_solo_1280x720.mp4"' in ln for ln in st_logs))
            self.assertTrue(any("triggered by completed scene S28_solo_1280x720.mp4" in ln for ln in st_logs))

        if shutil.which("node"):
            js_test = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const els = {};
const mk = (id) => (els[id] = els[id] || { id, style: {}, textContent: "", innerHTML: "", dataset: {}, value: "", children: [], classList: { toggle(){}, add(){}, remove(){}, contains(){ return true; } }, querySelectorAll: () => [], querySelector: () => null, addEventListener() {}, removeAttribute() {}, setAttribute() {}, load() {}, pause() {} });
let refreshCount = 0;
const ctx = {
  console, setTimeout, clearTimeout, setInterval: () => 1, clearInterval() {},
  fetch: async () => ({ ok: true, json: async () => ({}) }),
  document: { body: { appendChild() {} }, addEventListener() {}, getElementById: mk, createElement: (t) => mk("_"+t), querySelector: () => null, querySelectorAll: () => [] },
  escapeHtml: (s) => String(s ?? ""), showToast() {}, redrawTimeline() {}, updateMasterResolutionInfoUI() {},
  refreshProjectAssets: () => { refreshCount++; },
  isTwoPassScene: () => false,
  state: { currentSlug: "p", selectedSceneIdx: 0, projectData: { scenes: [{ id: "S36", start: 0, end: 12, chunks: [{ id: "c01" }, { id: "c02" }, { id: "c03" }] }], project: {} }, renderQueue: [] },
  _seamlessChainBridge: { findQueueItem: () => null, applyStatusesToDom() {}, fetchChunkStatus() {}, reloadPreview() {} },
};
ctx.window = ctx; ctx.global = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync("work/ui/static/js/seamless_chain_live.js", "utf8"), ctx);
vm.runInContext(fs.readFileSync("work/ui/static/js/master_and_export.js", "utf8"), ctx);
ctx.handleChunksUpdatedSSE('[CHUNKS_UPDATED] {"slug":"p","scene_id":"S36","chunk_id":"c01","state":"rendered","chunk_index":1,"chunk_total":3}');
assert.strictEqual(refreshCount, 0, "Intermediate chunk completion must not refreshProjectAssets/master UI");
ctx.handleChunksUpdatedSSE('[CHUNKS_UPDATED] {"slug":"p","scene_id":"S36","chunk_id":"c03","state":"rendered","chunk_index":3,"chunk_total":3}');
assert.strictEqual(refreshCount, 1, "Final chunk completion refreshes assets");
ctx.handleMasterStitchSSE('[MASTER_STITCH_START] {"slug":"p","trigger":"S28_solo_1280x720.mp4"}');
assert.ok(mk("masterStitchPhase").textContent.includes("S28_solo_1280x720.mp4"));
assert.ok(mk("masterStitchDetail").textContent.includes("S28_solo_1280x720.mp4"));
console.log("MASTER_STITCH_CHUNK_GUARD_OK");
"""
            nres2 = subprocess.run(["node", "-e", js_test], capture_output=True, text=True)
            self.assertEqual(nres2.returncode, 0, f"Node check failed:\n{nres2.stdout}\n{nres2.stderr}")
            self.assertIn("MASTER_STITCH_CHUNK_GUARD_OK", nres2.stdout)

    def test_19_crt_screen_from_start_follows_upstream_and_selective_color_filter(self):
        """CRT `screen_from_start` derives updated `anchor_end` images automatically whenever upstream renders change."""
        import contextlib
        import shutil
        from pipeline import crt_screen, seam_pipeline, stage2_hashes, seamless_chain

        try:
            import cv2  # type: ignore
            import numpy as np  # type: ignore
            has_cv2 = True
        except ImportError:
            cv2 = None
            np = None
            has_cv2 = False

        def _write_solid_mp4(mp4_p: Path, color: str, dur_s: float = 2.0) -> None:
            mp4_p.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                [
                    str(self.ffmpeg), "-y", "-v", "error", "-f", "lavfi",
                    "-i", f"color=c={color}:s=320x180:r=24:d={dur_s:.2f}",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                    str(mp4_p),
                ],
                check=True,
            )

        with tempfile.TemporaryDirectory(prefix="mvg_crt_dyn_") as td:
            pdir = Path(td) / "crt_proj"
            (pdir / "audio").mkdir(parents=True, exist_ok=True)
            (pdir / "work" / "anchors").mkdir(parents=True, exist_ok=True)
            _write_wav(pdir / "audio" / "master_audio.wav", dur_s=14.0)
            _make_jpg(self.ffmpeg, pdir / "work" / "anchors" / "A37.jpg", color="gold")
            _make_jpg(self.ffmpeg, pdir / "work" / "anchors" / "A38.jpg", color="teal")
            _make_jpg(self.ffmpeg, pdir / "work" / "anchors" / "A39.jpg", color="cyan")

            cfg_p = pdir / "crt_proj.json"
            cfg = {
                "project": {"name": "CRT", "master_audio": "audio/master_audio.wav", "fps": 24, "total_duration": 10.0},
                "profiles_file": str(WORKSPACE_ROOT / "model_profiles.json"),
                "models": {"default_video_renderer": 1, "default_video_resolution": 1},
                "anchors": [
                    {"filename": "A37.jpg", "prompt": "a37"},
                    {"filename": "A38.jpg", "prompt": "a38"},
                    {"filename": "A39.jpg", "prompt": "a39"},
                ],
                "scenes": [
                    {"id": "S35", "start": 0.0, "end": 4.0, "mode": "silent_locked", "stem": "silent", "anchor": "A37.jpg", "seed": 11, "prompt": "S35 sky"},
                    {
                        "id": "S36", "start": 4.0, "end": 10.0, "mode": "silent_locked", "stem": "silent",
                        "anchor": "A37.jpg", "anchor_end": "A39.jpg", "seed": 22, "continue_from": "prev",
                        "filters": {"selective_color_crt": {"start_sec": 0, "screen_from_start": True}},
                        "prompt": "Pull back out of CRT",
                        "chunks": [
                            {"id": "c01", "start_offset": 0.0, "end_offset": 3.0, "anchor_end": "A38.jpg", "prompt": "c01"},
                            {"id": "c02", "start_offset": 3.0, "end_offset": 6.0, "prompt": "c02"},
                        ],
                    },
                ],
            }
            cfg_p.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
            ctx = ProjectContext(cfg_p)
            s35_mp4 = ctx.renders_dir / "S35_silent_832x480.mp4"
            _write_solid_mp4(s35_mp4, "blue", dur_s=4.0)

            s36 = ctx.scenes[1]
            vrspec = ctx.resolve_video_renderer(s36)[1]
            _, a37_p = ctx.resolve_anchor_path("A37.jpg")
            _, a39_p = ctx.resolve_anchor_path("A39.jpg")

            def _fake_comp(_tmpl: Path, src_p: Path, out_p: Path, crt_cfg=None) -> bool:
                out_p.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(str(src_p), str(out_p))
                return True

            patch_ctx = (
                mock.patch.object(crt_screen, "composite_crt_screen_into_anchor", side_effect=_fake_comp)
                if not has_cv2
                else contextlib.nullcontext()
            )
            if has_cv2:
                # Paint real monochrome console with colored CRT rectangle into synthetic A38/A39 templates
                for anc_name, inner_bgr in (("A38.jpg", (40, 200, 120)), ("A39.jpg", (200, 180, 40))):
                    img = np.full((180, 320, 3), 90, dtype=np.uint8)
                    img[45:135, 90:230] = inner_bgr
                    cv2.imwrite(str(ctx.anchors_dir / anc_name), img)

            with patch_ctx:
                prm1_c1 = seam_pipeline.compute_chunk_step_params(
                    ctx, s36, s36["chunks"][0], 1, 2, vrspec, 24.0, 0.0, 0.0, 4.0, 22, "silent", "", "P", a37_p, a39_p, 18, True,
                )
                prm1_c2 = seam_pipeline.compute_chunk_step_params(
                    ctx, s36, s36["chunks"][1], 2, 2, vrspec, 24.0, 0.0, 0.0, 4.0, 22, "silent", "", "P", a37_p, a39_p, 18, True,
                )
                self.assertTrue(str(prm1_c1["ch_end"].name).startswith("crt_S36_A38_"))
                self.assertTrue(str(prm1_c2["ch_end"].name).startswith("crt_S36_A39_"))
                self.assertTrue(prm1_c1["ch_end"].is_file() and prm1_c2["ch_end"].is_file())
                h_before = stage2_hashes.compute_project_task_hashes(ctx)["S36_silent_832x480"][0]

                # Now change S35 render on disk without touching A38/A39 or S36 config
                time.sleep(0.05)
                _write_solid_mp4(s35_mp4, "orange", dur_s=4.0)
                prm2_c1 = seam_pipeline.compute_chunk_step_params(
                    ctx, s36, s36["chunks"][0], 1, 2, vrspec, 24.0, 0.0, 0.0, 4.0, 22, "silent", "", "P", a37_p, a39_p, 18, True,
                )
                prm2_c2 = seam_pipeline.compute_chunk_step_params(
                    ctx, s36, s36["chunks"][1], 2, 2, vrspec, 24.0, 0.0, 0.0, 4.0, 22, "silent", "", "P", a37_p, a39_p, 18, True,
                )
                self.assertNotEqual(prm1_c1["ch_end"], prm2_c1["ch_end"])
                self.assertNotEqual(prm1_c2["ch_end"], prm2_c2["ch_end"])
                self.assertFalse(prm1_c1["ch_end"].exists(), "Stale derived A38 image must be cleaned up")
                h_after = stage2_hashes.compute_project_task_hashes(ctx)["S36_silent_832x480"][0]
                self.assertNotEqual(h_before, h_after)

                # Unchunked runtime refresh updates image_end dynamically too
                s36_flat = dict(s36)
                s36_flat.pop("chunks", None)
                t_flat = {"image_end": str(a39_p), "video_source": str(ctx.renders_dir / "tails" / "S35_silent_832x480_ov18_tail.mp4")}
                seamless_chain.refresh_runtime_inter_scene_task(ctx, s36_flat, t_flat)
                self.assertIn("crt_S36_A39_", Path(t_flat["image_end"]).name)

            if has_cv2:
                # Verify real OpenCV Coons composite puts src color (magenta) inside screen & leaves chassis monochrome
                tmpl_p = Path(td) / "tmpl_real.jpg"
                src_p = Path(td) / "src_real.png"
                comp_p = Path(td) / "comp_real.jpg"
                tmpl_img = np.full((180, 320, 3), 80, dtype=np.uint8)
                tmpl_img[34:146, 74:246] = (18, 18, 18)  # dark rubber CRT gasket around aperture
                tmpl_img[22:34, 150:240] = (92, 108, 128)  # faint warm reflection on chrome bezel above gasket
                tmpl_img[40:140, 80:240] = (40, 210, 60)  # original green screen
                src_img = np.full((180, 320, 3), (200, 30, 190), dtype=np.uint8)  # vivid magenta start image
                cv2.imwrite(str(tmpl_p), tmpl_img)
                cv2.imwrite(str(src_p), src_img)
                self.assertTrue(crt_screen.composite_crt_screen_into_anchor(tmpl_p, src_p, comp_p))
                comp = cv2.imread(str(comp_p))
                center_px = comp[90, 160].astype(int)
                edge_px = comp[15, 15].astype(int)
                gasket_px = comp[36, 200].astype(int)
                bezel_refl_px = comp[27, 200].astype(int)
                self.assertGreater(center_px[0], center_px[1] + 60, "Center screen must show magenta source, not old green")
                self.assertGreater(center_px[2], center_px[1] + 60, "Center screen red channel must match magenta source")
                self.assertLessEqual(max(abs(int(edge_px[0]) - int(edge_px[1])), abs(int(edge_px[1]) - int(edge_px[2]))), 6, "Bezel chassis must stay greyscale")
                self.assertLess(int(gasket_px.max()), 50, "Dark inner CRT gasket must not be overwritten by screen")
                self.assertLessEqual(max(abs(int(bezel_refl_px[0]) - int(bezel_refl_px[1])), abs(int(bezel_refl_px[1]) - int(bezel_refl_px[2]))), 6, "Warm chrome bezel reflection outside gasket must never bridge into CRT mask")

                # Verify improved selective_color_crt keeps frame 0 full-screen sunset color & masks chassis later
                flt_mp4 = Path(td) / "crt_filter_test.mp4"
                vw = cv2.VideoWriter(str(flt_mp4), cv2.VideoWriter_fourcc(*"mp4v"), 24.0, (320, 180))
                for i in range(10):
                    fr = np.full((180, 320, 3), (70, 110, 220), dtype=np.uint8) if i < 4 else np.full((180, 320, 3), (95, 100, 120), dtype=np.uint8)
                    if i >= 4:
                        fr[40:140, 80:240] = (70, 110, 220)  # warm red-orange inside CRT even with H < 10
                    vw.write(fr)
                vw.release()
                self.assertTrue(crt_screen.apply_selective_color_crt_video(self.ffmpeg, flt_mp4, {"start_sec": 0}, fps=24.0))
                cap = cv2.VideoCapture(str(flt_mp4))
                ok0, f0 = cap.read()
                cap.set(cv2.CAP_PROP_POS_FRAMES, 8)
                ok8, f8 = cap.read()
                cap.release()
                self.assertTrue(ok0 and ok8)
                self.assertGreater(float(cv2.cvtColor(f0, cv2.COLOR_BGR2HSV)[:, :, 1].mean()), 60.0, "Frame 0 full-screen edge-to-edge color must be preserved")
                f8_edge = f8[10, 10].astype(int)
                self.assertLessEqual(max(abs(int(f8_edge[0]) - int(f8_edge[1])), abs(int(f8_edge[1]) - int(f8_edge[2]))), 8, "Chassis outside CRT must be forced monochrome")
                f8_ctr = cv2.cvtColor(f8[85:95, 155:165], cv2.COLOR_BGR2HSV)[:, :, 1].mean()
                self.assertGreater(float(f8_ctr), 60.0, "CRT interior warm hues must remain vivid")


if __name__ == "__main__":
    unittest.main()
