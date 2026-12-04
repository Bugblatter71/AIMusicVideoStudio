"""Tests for the three-tier automated render critique system (Tier 0 CPU, Tier 1 VLM checklists, Studio API & CLI)."""

from __future__ import annotations

import json
import math
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import wave
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
WORK_DIR = WORKSPACE_ROOT / "work"
if str(WORK_DIR) not in sys.path:
    sys.path.insert(0, str(WORK_DIR))
if str(WORK_DIR / "ui") not in sys.path:
    sys.path.insert(0, str(WORK_DIR / "ui"))

from pipeline import critique, critique_vlm  # noqa: E402
from pipeline.context import ProjectContext  # noqa: E402
from pipeline.media_utils import resolve_ffmpeg_path  # noqa: E402
from ui import server, server_critique  # noqa: E402
from ui.server_routes import StudioRequestHandler  # noqa: E402


FFMPEG = resolve_ffmpeg_path(WORKSPACE_ROOT, "", None)


def _write_pulsed_wav(path: Path, pulses: list[tuple[float, float]], duration_s: float = 6.0, sr: int = 8000) -> None:
    """Writes mono 16-bit WAV with 440Hz tone bursts at `pulses` = [(t0, t1), ...]."""
    path.parent.mkdir(parents=True, exist_ok=True)
    n = int(round(duration_s * sr))
    frames = bytearray()
    for i in range(n):
        t = i / sr
        active = any(t0 <= t <= t1 for t0, t1 in pulses)
        val = int(18000 * math.sin(2.0 * math.pi * 440.0 * t)) if active else 0
        frames += struct.pack("<h", val)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(frames))


def _ffmpeg_run(args: list[str]) -> None:
    res = subprocess.run([str(FFMPEG), "-y", "-v", "error", *args], capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {res.stderr}")


def _write_test_project(tmp_root: Path, slug: str = "crit_proj") -> tuple[Path, Path]:
    pdir = tmp_root / "projects" / slug
    for sub in ("audio", "work/anchors", "work/renders", "work/jobs", "work/strips", "work/critique"):
        (pdir / sub).mkdir(parents=True, exist_ok=True)
    master_wav = pdir / "audio" / "master.wav"
    _write_pulsed_wav(master_wav, [(0.8, 1.1), (2.0, 2.3)], duration_s=4.0)
    # Monochrome greyscale anchor (1280x720) & color-leaked mono anchor
    _ffmpeg_run(["-f", "lavfi", "-i", "color=c=gray:s=1280x720:d=0.1", "-frames:v", "1", str(pdir / "work" / "anchors" / "A01_Mono_Clean.jpg")])
    _ffmpeg_run(["-f", "lavfi", "-i", "color=c=red:s=1280x720:d=0.1", "-frames:v", "1", str(pdir / "work" / "anchors" / "A02_Mono_Leaked.jpg")])
    # Low-res color anchor (256x144)
    _ffmpeg_run(["-f", "lavfi", "-i", "color=c=royalblue:s=256x144:d=0.1", "-frames:v", "1", str(pdir / "work" / "anchors" / "A03_Color_LowRes.jpg")])

    clip = pdir / "work" / "renders" / "S01_solo_832x480.mp4"
    _ffmpeg_run([
        "-f", "lavfi", "-i", "testsrc=s=320x180:r=24:d=3",
        "-i", str(master_wav), "-t", "3",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(clip),
    ])
    # Clear 50KB clip check if needed
    if clip.stat().st_size <= 55000:
        with open(clip, "ab") as f:
            f.write(b"\x00" * (60000 - clip.stat().st_size))

    cfg = {
        "project": {
            "name": "Critique Test",
            "fps": 24,
            "total_duration": 6.0,
            "master_audio": "audio/master.wav",
            "stems": {"master": "audio/master.wav"},
            "directories": {"anchors": "work/anchors", "renders": "work/renders", "trimmed": "work/trimmed", "review_strips": "work/strips"},
        },
        "models": {"default_video_renderer": 1},
        "characters": {
            "robot": {
                "display_name": "Robot",
                "physical_traits": "brushed steel face with glowing eyes",
                "critique_checks": [{"q": "Is a metal humanoid robot visible?", "expect": "yes"}],
            }
        },
        "anchors": [
            {"filename": "A01_Mono_Clean.jpg", "prompt": "Strictly monochrome film shot of @robot in dark hall"},
            {"filename": "A02_Mono_Leaked.jpg", "prompt": "Strictly greyscale shot of corridor", "negative_prompt": "wooden doorway"},
            {"filename": "A03_Color_LowRes.jpg", "prompt": "Full-color vivid sunset ballroom"},
            {"filename": "A04_Missing.jpg", "prompt": "Full-color shot of stage"},
        ],
        "scenes": [
            {
                "id": "S01",
                "start": 0.0,
                "end": 3.0,
                "mode": "solo",
                "stem": "master",
                "anchor": "A01_Mono_Clean.jpg",
                "anchor_end": "A02_Mono_Leaked.jpg",
                "prompt": "Medium shot of @robot singing in dark studio",
                "negative_prompt": "wooden doorway, watermark",
                "critique_checks": [{"q": "Are both eyes visible?", "expect": "yes"}],
                "filters": {"monochrome": True},
            },
            {
                "id": "S02",
                "start": 3.0,
                "end": 6.0,
                "mode": "silent_locked",
                "stem": "silent",
                "anchor": "A03_Color_LowRes.jpg",
                "prompt": "Calm full-color camera hold",
            },
        ],
    }
    cfg_path = pdir / f"{slug}.json"
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return pdir, cfg_path


class TestCritiqueSystem(unittest.TestCase):
    def test_01_motion_freeze_and_static_hold(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            mp4 = p / "freeze.mp4"
            # Moving sine bars across every cell in c01 (0-2.5s), frozen bars with tiny blinking center patch in c02 (2.5-5s)
            _ffmpeg_run([
                "-f", "lavfi", "-i", "nullsrc=s=160x90:r=24:d=2.5,geq=lum='128+90*sin(0.25*X+1.1*N)':cb=128:cr=128",
                "-f", "lavfi", "-i", "color=c=black:s=160x90:r=24:d=2.5",
                "-filter_complex", "[0:v]format=yuv420p[a];[1:v]drawbox=x=70:y=35:w=20:h=20:color=white:t=fill:enable='lt(mod(n,4),2)',format=yuv420p[b];[a][b]concat=n=2:v=1:a=0",
                "-c:v", "libx264", str(mp4),
            ])
            res_dyn = critique.analyze_clip(
                FFMPEG, mp4, fps=24.0, expected_frames=120,
                chunk_frames=[("c01", 60), ("c02", 60)],
                dynamic_chunks={"c01", "c02"},
            )
            codes = [(i["sev"], i["code"]) for i in res_dyn["issues"]]
            self.assertIn(("high", "motion_freeze"), codes)
            sheet = critique.make_flag_sheet(FFMPEG, mp4, res_dyn["issues"], p / "flags.jpg", fps=24.0)
            self.assertIsNotNone(sheet)
            self.assertTrue(sheet.is_file())

            # Same freeze when prompt marks c02 as static_ok downgrades severity to low
            res_hold = critique.analyze_clip(
                FFMPEG, mp4, fps=24.0, expected_frames=120,
                chunk_frames=[("c01", 60), ("c02", 60)],
                static_ok={"c02"}, dynamic_chunks=set(),
            )
            self.assertIn(("low", "motion_freeze"), [(i["sev"], i["code"]) for i in res_hold["issues"]])
            self.assertNotIn("high", [i["sev"] for i in res_hold["issues"] if i["code"] == "motion_freeze"])

    def test_02_hard_cut_and_planned_cut_exclusion(self):
        with tempfile.TemporaryDirectory() as td:
            mp4 = Path(td) / "cut.mp4"
            _ffmpeg_run([
                "-f", "lavfi", "-i", "color=c=navy:s=160x90:r=24:d=1.5",
                "-f", "lavfi", "-i", "color=c=orange:s=160x90:r=24:d=1.5",
                "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0,format=yuv420p",
                "-c:v", "libx264", str(mp4),
            ])
            unplanned = critique.analyze_clip(FFMPEG, mp4, fps=24.0)
            cuts = [i for i in unplanned["issues"] if i["code"] == "hard_cut"]
            self.assertTrue(cuts, f"Expected hard_cut in {unplanned['issues']}")

            # Exact cut frame excluded via planned_cuts produces zero hard_cut errors
            planned = critique.analyze_clip(FFMPEG, mp4, fps=24.0, planned_cuts={35, 36, 37})
            self.assertFalse([i for i in planned["issues"] if i["code"] == "hard_cut"])

    def test_03_chunk_drift_and_lipsync_offset_drift(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            # Build 6s audio with 5 bursts at t=0.6, 1.8, 3.0, 4.2, 5.2
            pulses = [(0.6, 0.85), (1.8, 2.05), (3.0, 3.25), (4.2, 4.45), (5.2, 5.45)]
            wav = p / "lip.wav"
            _write_pulsed_wav(wav, pulses, duration_s=6.0)

            def _make_lip_clip(out_p: Path, offsets: list[float]):
                # Progressively shift visual mouth flash vs audio pulses across chunks (c01: 0..2s, c02: 2..4s, c03: 4..6s)
                conds = []
                for idx, (t0, t1) in enumerate(pulses):
                    off = offsets[min(idx // 2, len(offsets) - 1)]
                    conds.append(f"between(t\\,{t0 + off:.2f}\\,{t1 + off:.2f})")
                expr = "+".join(conds)
                _ffmpeg_run([
                    "-f", "lavfi", "-i", "color=c=black:s=160x90:r=24:d=6",
                    "-i", str(wav),
                    "-vf", f"drawbox=x=60:y=30:w=40:h=24:color=white:t=fill:enable='{expr}',format=yuv420p",
                    "-c:v", "libx264", "-c:a", "aac", "-shortest", str(out_p),
                ])

            synced_mp4 = p / "synced.mp4"
            _make_lip_clip(synced_mp4, [0.0, 0.0, 0.0])
            res_ok = critique.analyze_clip(FFMPEG, synced_mp4, fps=24.0, expected_frames=144,
                                           chunk_frames=[("c01", 48), ("c02", 48), ("c03", 48)], vocal=True)
            self.assertGreaterEqual(res_ok["metrics"]["lipsync_r"], 0.45)
            self.assertLessEqual(abs(res_ok["metrics"]["lipsync_lag_ms"]), 90)

            drift_mp4 = p / "drift.mp4"
            # Positive video delay across chunks (+0s, +0.17s, +0.29s) + short expected_frames (drift)
            _make_lip_clip(drift_mp4, [0.0, 0.17, 0.29])
            res_bad = critique.analyze_clip(FFMPEG, drift_mp4, fps=24.0, expected_frames=150,
                                            chunk_frames=[("c01", 48), ("c02", 48), ("c03", 48)], vocal=True)
            codes = {i["code"] for i in res_bad["issues"]}
            self.assertIn("chunk_drift", codes)
            self.assertIn("clip_short", codes)
            self.assertTrue("lipsync_offset" in codes or "lipsync_drift" in codes, f"Expected lip-sync issue in {res_bad['issues']}")

    def test_04_look_discipline_and_anchors_preflight(self):
        with tempfile.TemporaryDirectory() as td:
            pdir, cfg_path = _write_test_project(Path(td))
            ctx = ProjectContext(cfg_path)

            # Colour testsrc flagged for color_leak under monochrome scene S01
            s01 = critique.critique_scene(ctx, "S01", force=True)
            codes_s01 = {i["code"] for i in s01["tier0"]["issues"]}
            self.assertIn("color_leak", codes_s01)
            self.assertTrue((pdir / "work" / "critique" / "S01.json").is_file())
            self.assertEqual(critique.summarize(s01)["state"], "bad")

            # Anchors pre-flight
            adoc = critique.critique_anchors(ctx, force=True)
            anc = adoc["anchors"]
            self.assertEqual(anc["A01"]["status"], "ok")
            self.assertIn("color_leak", {i["code"] for i in anc["A02"]["tier0"]["issues"]})
            self.assertIn("low_res", {i["code"] for i in anc["A03"]["tier0"]["issues"]})
            self.assertEqual(anc["A04"]["status"], "missing")
            rep = critique.format_anchors_report(adoc, only_issues=True)
            self.assertIn("ANCHOR A02 [BAD]", rep)
            self.assertNotIn("ANCHOR A01", rep)

    def test_05_vlm_checklists_vram_selection_and_summarize(self):
        with tempfile.TemporaryDirectory() as td:
            pdir, cfg_path = _write_test_project(Path(td))
            ctx = ProjectContext(cfg_path)
            sc = ctx.scenes[0]
            checks = critique_vlm.build_scene_checklist(sc, ctx.characters)
            qs = {c["q"] for c in checks}
            self.assertIn("Are both eyes visible?", qs)
            self.assertIn("Is the image entirely black-and-white with no color?", qs)
            self.assertIn("Is a metal humanoid robot visible?", qs)
            self.assertIn("Are the robot's eyes glowing?", qs)
            self.assertIn("Is a doorway visible?", qs)

            # VRAM tier selection: RTX 4080 (>=13.5 GB) picks 8B when present; RTX 3070 (8 GB) picks 4B
            wgp = Path(td) / "wgp"
            for fld, fn in critique_vlm.VLM_CATALOG.values():
                (wgp / "ckpts" / fld).mkdir(parents=True, exist_ok=True)
                (wgp / "ckpts" / fld / fn).write_bytes(b"0")
            self.assertEqual(critique_vlm.select_vlm_spec(wgp, total_vram_gb=16.0)[0], "Qwen3-VL-8B-Instruct")
            self.assertEqual(critique_vlm.select_vlm_spec(wgp, total_vram_gb=8.0)[0], "Qwen3-VL-4B-Instruct")

            # Legacy config/tokenizer files (used by Wan2GP Qwen3-VL-8B-Instruct exports) resolve cleanly
            import struct as _struct
            f8 = wgp / "ckpts" / "Qwen3-VL-8B-Instruct"
            (f8 / "config_legacy.json").write_text('{"model_type": "qwen3_vl", "tie_word_embeddings": false}', encoding="utf-8")
            (f8 / "tokenizer_legacy.json").write_text("{}", encoding="utf-8")
            (f8 / "tokenizer_config_legacy.json").write_text('{"tokenizer_class": "Qwen2Tokenizer", "added_tokens_decoder": {}}', encoding="utf-8")
            # Untied safetensors without lm_head must fall back to 4B instead of scoring garbage
            hdr_no_head = json.dumps({"language_model.embed_tokens.weight": {"dtype": "BF16", "shape": [1], "data_offsets": [0, 2]}}).encode("utf-8")
            fn8 = critique_vlm.VLM_CATALOG["8b"][1]
            (f8 / fn8).write_bytes(_struct.pack("<Q", len(hdr_no_head)) + hdr_no_head)
            self.assertEqual(critique_vlm.select_vlm_spec(wgp, total_vram_gb=16.0)[0], "Qwen3-VL-4B-Instruct")
            hdr_with_head = json.dumps({"lm_head.weight": {"dtype": "BF16", "shape": [1], "data_offsets": [0, 2]}}).encode("utf-8")
            (f8 / fn8).write_bytes(_struct.pack("<Q", len(hdr_with_head)) + hdr_with_head)
            self.assertEqual(critique_vlm.select_vlm_spec(wgp, total_vram_gb=16.0)[0], "Qwen3-VL-8B-Instruct")
            self.assertEqual(critique_vlm._resolve_vlm_config_path(f8), f8 / "config_legacy.json")
            from types import SimpleNamespace as _NS
            from unittest import mock as _mock
            m_tok = _mock.MagicMock(return_value="LEGACY_TOK")
            fake_tf = _NS(AutoTokenizer=_mock.MagicMock(), Qwen2TokenizerFast=m_tok)
            with _mock.patch.dict(sys.modules, {"transformers": fake_tf}):
                self.assertEqual(critique_vlm._load_vlm_tokenizer(f8), "LEGACY_TOK")
                m_tok.assert_called_once()
                _, kwargs = m_tok.call_args
                self.assertEqual(kwargs.get("tokenizer_file"), str(f8 / "tokenizer_legacy.json"))
                self.assertNotIn("tokenizer_class", kwargs)
                self.assertNotIn("added_tokens_decoder", kwargs)

            # apply_vlm_results + summarize confidence fallback
            wgp_real = wgp
            job, meta = critique_vlm.build_vlm_job(ctx, wgp_real, scene_ids=["S01"], anchors=True)
            self.assertTrue(any(it["kind"] == "scene" and it["key"] == "S01" for it in job["items"]))
            self.assertTrue(any(it["kind"] == "anchor_pair" for it in job["items"]))
            mock_payload = {
                "model": "Qwen3-VL-4B-Instruct", "device": "cuda", "elapsed": 1.2,
                "results": [{"key": "S01", "kind": "scene", "checks": [
                    {"q": "Are both eyes visible?", "expect": "yes", "answer": "no", "p_yes": 0.1},
                ]}],
            }
            critique_vlm.apply_vlm_results(ctx, mock_payload, meta)
            loaded = critique.load_scene_critique(ctx, "S01")
            self.assertFalse(loaded["tier1_pending"])
            self.assertGreaterEqual(critique.summarize(loaded)["high"], 1)

    def test_06_studio_server_endpoints_gpu_guard_and_post_render_hook(self):
        import io
        from http import HTTPStatus
        from unittest import mock

        class _DummyHandler(StudioRequestHandler):
            def __init__(self, method: str, path: str, body_dict: dict | None = None):
                self.command = method
                self.path = path
                raw = json.dumps(body_dict).encode("utf-8") if body_dict is not None else b""
                self.headers = {"Content-Length": str(len(raw)), "Content-Type": "application/json"} if body_dict is not None else {}
                self.rfile = io.BytesIO(raw)
                self.wfile = io.BytesIO()
                self.status = None
                self.resp_headers = {}

            def send_response(self, status, message=None): self.status = int(status)
            def send_header(self, k, v): self.resp_headers[k] = v
            def end_headers(self): pass
            def send_error(self, code, message=None, explain=None): self.status = int(code)
            def json_body(self): return json.loads(self.wfile.getvalue().decode("utf-8"))

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            pdir, cfg_path = _write_test_project(tmp, slug="api_proj")
            orig_p, orig_b = server.PROJECTS_DIR, server.BACKUP_DIR
            server.PROJECTS_DIR = tmp / "projects"
            server.BACKUP_DIR = tmp / "backup"
            server.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
            try:
                # 1. GET scene critique computes Tier 0 & generates sheet
                h1 = _DummyHandler("GET", "/api/project/api_proj/critique/S01")
                StudioRequestHandler.do_GET(h1)
                self.assertEqual(h1.status, 200)
                d = h1.json_body()
                self.assertTrue(d["success"])
                self.assertEqual(d["summary"]["state"], "bad")
                self.assertTrue(d["sheet_url"].startswith("/media/api_proj/critique/"))

                # 2. Fetch flag contact sheet via /media/.../critique/ & verify path traversal blocked
                sheet_url = d["sheet_url"].split("?")[0]
                h2 = _DummyHandler("GET", sheet_url)
                StudioRequestHandler.do_GET(h2)
                self.assertEqual(h2.status, 200)
                self.assertGreater(len(h2.wfile.getvalue()), 500)

                h_bad = _DummyHandler("GET", "/media/api_proj/critique/../../api_proj.json")
                StudioRequestHandler.do_GET(h_bad)
                self.assertIn(h_bad.status, (403, 404))

                # 3. Queue endpoint attaches critique badges onto done_queue
                server.record_done_items(server, pdir, [{"output_filename": "S01_solo_832x480", "filename": "S01_solo_832x480.mp4", "scene_id": "S01", "completed_at": time.time(), "status": "completed"}], only_completed=True)
                hq = _DummyHandler("GET", "/api/project/api_proj/queue")
                StudioRequestHandler.do_GET(hq)
                self.assertEqual(hq.status, 200)
                qd = hq.json_body()
                done_s01 = [x for x in qd["done_queue"] if x.get("scene_id") == "S01"]
                self.assertTrue(done_s01 and done_s01[0].get("critique", {}).get("state") == "bad")

                # 4. POST /critique/run with run_vlm=true when local GPU is busy returns 409 CONFLICT
                server.engine_workers["local"]["running"] = True
                hv = _DummyHandler("POST", "/api/project/api_proj/critique/run", {"scene_id": "S01", "run_vlm": True})
                StudioRequestHandler.do_POST(hv)
                self.assertEqual(hv.status, 409)
                self.assertTrue(hv.json_body().get("gpu_busy"))
                server.engine_workers["local"]["running"] = False

                # 5. Async post-render hook writes cache & broadcasts [CRITIQUE_UPDATED]
                (pdir / "work" / "critique" / "S01.json").unlink()
                server_critique.schedule_post_render_critique(server, cfg_path, "api_proj", "S01_solo_832x480", scene_id="S01")
                deadline = time.time() + 10.0
                while time.time() < deadline and not (pdir / "work" / "critique" / "S01.json").is_file():
                    time.sleep(0.1)
                self.assertTrue((pdir / "work" / "critique" / "S01.json").is_file())

                # 6. Provenance / freshness detection: compute=0 flags stale take if active clip changes, normal GET auto-refreshes
                old_json = json.loads((pdir / "work" / "critique" / "S01.json").read_text(encoding="utf-8"))
                old_json["take_key"] = "take_old:123:456"
                old_json["clip"] = "S01_old_take.mp4"
                (pdir / "work" / "critique" / "S01.json").write_text(json.dumps(old_json), encoding="utf-8")
                h_stale = _DummyHandler("GET", "/api/project/api_proj/critique/S01?compute=0")
                StudioRequestHandler.do_GET(h_stale)
                stale_body = h_stale.json_body()
                self.assertFalse(stale_body["is_current"])
                self.assertEqual(stale_body["checked_clip"], "S01_old_take.mp4")
                self.assertTrue(stale_body["active_clip"].startswith("S01_solo_832x480"))

                h_fresh = _DummyHandler("GET", "/api/project/api_proj/critique/S01")
                StudioRequestHandler.do_GET(h_fresh)
                fresh_body = h_fresh.json_body()
                self.assertTrue(fresh_body["is_current"])
                self.assertEqual(fresh_body["checked_clip"], fresh_body["active_clip"])
                self.assertTrue(fresh_body["checked_at"])

                # 7. Project summary exposes issues + pending VLM queue, /queue exposes vlm_queue separately, and /dismiss clears it
                with mock.patch.object(critique_vlm, "find_wgp_python", return_value=Path(sys.executable)), \
                     mock.patch.object(critique_vlm, "find_wgp_root", return_value=tmp / "wgp"):
                    h_sum = _DummyHandler("GET", "/api/project/api_proj/critique")
                    StudioRequestHandler.do_GET(h_sum)
                    self.assertEqual(h_sum.status, 200)
                    sum_b = h_sum.json_body()
                    self.assertIn("S01", sum_b.get("issues") or {})
                    self.assertTrue(any(it.get("id") == "vlm:S01" and it.get("stage") == "critique" for it in (sum_b.get("vlm_queue") or [])))

                    hq2 = _DummyHandler("GET", "/api/project/api_proj/queue")
                    StudioRequestHandler.do_GET(hq2)
                    self.assertEqual(hq2.status, 200)
                    qd2 = hq2.json_body()
                    self.assertTrue(any(it.get("id") == "vlm:S01" for it in (qd2.get("vlm_queue") or [])))
                    self.assertFalse(any(it.get("stage") == "critique" for it in (qd2.get("queue") or [])))

                    h_dis = _DummyHandler("POST", "/api/project/api_proj/critique/dismiss", {"scene_id": "S01"})
                    StudioRequestHandler.do_POST(h_dis)
                    self.assertEqual(h_dis.status, 200)
                    dis_b = h_dis.json_body()
                    self.assertEqual(dis_b.get("vlm_queue"), [])
                    self.assertFalse(critique.load_scene_critique(ProjectContext(cfg_path), "S01").get("tier1_pending"))

                    # 8. POST /critique/queue enqueues even while local GPU is busy and re-queues already-checked scenes without executing VLM
                    doc_s01 = critique.load_scene_critique(ProjectContext(cfg_path), "S01")
                    doc_s01["tier1"] = {"model": "Qwen3-VL-4B-Instruct", "checked_at": time.time(), "take_key": doc_s01["take_key"], "checks": []}
                    doc_s01["tier1_pending"] = False
                    critique.save_scene_critique(ProjectContext(cfg_path), "S01", doc_s01)
                    server.engine_workers["local"]["running"] = True
                    with mock.patch.object(critique_vlm, "run_vlm_critique") as m_run_vlm:
                        h_q_vlm = _DummyHandler("POST", "/api/project/api_proj/critique/queue", {"scene_id": "S01"})
                        StudioRequestHandler.do_POST(h_q_vlm)
                    self.assertEqual(h_q_vlm.status, 200)
                    qb = h_q_vlm.json_body()
                    self.assertTrue(qb.get("queued"))
                    self.assertEqual(qb.get("vlm_status"), "queued")
                    self.assertFalse(qb.get("vlm_running"))
                    self.assertTrue(any(it.get("id") == "vlm:S01" for it in (qb.get("vlm_queue") or [])))
                    m_run_vlm.assert_not_called()
                    server.engine_workers["local"]["running"] = False
            finally:
                server.PROJECTS_DIR = orig_p
                server.BACKUP_DIR = orig_b
                server.engine_workers["local"]["running"] = False

    def test_08_idle_gpu_auto_vlm_drain_and_busy_deferral(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            pdir, cfg_path = _write_test_project(tmp, slug="vlm_auto")
            orig_p, orig_b = server.PROJECTS_DIR, server.BACKUP_DIR
            server.PROJECTS_DIR = tmp / "projects"
            server.BACKUP_DIR = tmp / "backup"
            server.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
            server._allow_auto_vlm_in_tests = True
            calls: list[list[str]] = []

            def _fake_vlm(ctx, scene_ids=None, **kw):
                calls.append(list(scene_ids or []))
                for sid in scene_ids or []:
                    d = critique.load_scene_critique(ctx, sid)
                    d["tier1"] = {"model": "Qwen3-VL-4B-Instruct", "checked_at": time.time(), "take_key": d["take_key"], "checks": [{"q": "Are both eyes visible?", "expect": "yes", "answer": "yes", "p_yes": 0.99, "passed": True}]}
                    d["tier1_pending"] = False
                    critique.save_scene_critique(ctx, sid, d)
                return {"updated_scenes": list(scene_ids or []), "model": "Qwen3-VL-4B-Instruct", "elapsed": 0.1, "results": []}

            try:
                ctx = ProjectContext(cfg_path)
                critique.critique_scene(ctx, "S01", force=True)

                with mock.patch.object(critique_vlm, "find_wgp_root", return_value=tmp / "wgp"), \
                     mock.patch.object(critique_vlm, "find_wgp_python", return_value=Path(sys.executable)), \
                     mock.patch.object(critique_vlm, "run_vlm_critique", side_effect=_fake_vlm), \
                     mock.patch.object(server_critique, "_external_gpu_busy", return_value=False):
                    # Busy local GPU defers auto VLM
                    server.engine_workers["local"]["running"] = True
                    server_critique.schedule_idle_vlm_drain(server, cfg_path, "vlm_auto")
                    time.sleep(0.15)
                    self.assertEqual(calls, [])

                    # Idle local GPU automatically drains pending Tier 1 VLM and marks take verified
                    server.engine_workers["local"]["running"] = False
                    server_critique.schedule_idle_vlm_drain(server, cfg_path, "vlm_auto")
                    deadline = time.time() + 5.0
                    while time.time() < deadline and not calls:
                        time.sleep(0.05)
                    time.sleep(0.15)
                    self.assertEqual(calls, [["S01"]])
                    updated = critique.load_scene_critique(ctx, "S01")
                    self.assertFalse(updated["tier1_pending"])
                    self.assertEqual(updated["tier1"]["model"], "Qwen3-VL-4B-Instruct")
            finally:
                server._allow_auto_vlm_in_tests = False
                server.engine_workers["local"]["running"] = False
                server.PROJECTS_DIR = orig_p
                server.BACKUP_DIR = orig_b

    def test_07_cli_critique_scene_json(self):
        with tempfile.TemporaryDirectory() as td:
            _, cfg_path = _write_test_project(Path(td))
            cli = WORKSPACE_ROOT / ".agents" / "skills" / "mvg-media-inspector" / "scripts" / "critique_scene.py"
            res = subprocess.run([sys.executable, str(cli), str(cfg_path), "S01", "--anchors", "--json"], capture_output=True, text=True, timeout=30)
            self.assertEqual(res.returncode, 0, res.stderr)
            out = json.loads(res.stdout)
            self.assertEqual(out["scenes"][0]["scene_id"], "S01")
            self.assertIn("A02", out["anchors"]["anchors"])


if __name__ == "__main__":
    unittest.main()
