"""Unit and HTTP integration tests for take-targeted critique, scaled VLM scoring, batch wake, and 409 conflict guard."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
WORK_DIR = WORKSPACE_ROOT / "work"
SCRIPTS_DIR = WORKSPACE_ROOT / ".agents" / "skills" / "mvg-queue-and-wan2gp" / "scripts"
for p in (WORK_DIR, WORK_DIR / "ui", SCRIPTS_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from pipeline import critique, critique_takes, critique_vlm, fal_catalog, takes  # noqa: E402
from pipeline.context import ProjectContext  # noqa: E402
from pipeline.media_utils import resolve_ffmpeg_path  # noqa: E402
from ui import server, server_agent_wake, server_critique  # noqa: E402
from ui.server_routes import StudioRequestHandler  # noqa: E402

FFMPEG = resolve_ffmpeg_path(WORKSPACE_ROOT, "", None)


def _ff(args: list[str]) -> None:
    res = subprocess.run([str(FFMPEG), "-y", "-v", "error", *args], capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {res.stderr}")


def _make_clip(dst: Path, wav: Path, vf_expr: str = "testsrc=s=320x180:r=24:d=3,hue=s=0") -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    _ff([
        "-f", "lavfi", "-i", vf_expr, "-i", str(wav), "-t", "3",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(dst),
    ])
    if dst.stat().st_size < 60000:
        with open(dst, "ab") as f:
            f.write(b"\x00" * (60000 - dst.stat().st_size))


def _seed_project(tmp_root: Path, slug: str = "wake_proj") -> tuple[Path, Path]:
    from tests.test_critique import _write_pulsed_wav
    pdir = tmp_root / "projects" / slug
    for sub in ("audio", "work/anchors", "work/renders", "work/jobs", "work/strips", "work/critique"):
        (pdir / sub).mkdir(parents=True, exist_ok=True)
    wav = pdir / "audio" / "master.wav"
    _write_pulsed_wav(wav, [(0.6, 1.0), (1.8, 2.2)], duration_s=3.5)
    _ff(["-f", "lavfi", "-i", "color=c=gray:s=1280x720:d=0.1", "-frames:v", "1", str(pdir / "work" / "anchors" / "A01_Start.jpg")])
    _ff(["-f", "lavfi", "-i", "color=c=gray:s=1280x720:d=0.1", "-frames:v", "1", str(pdir / "work" / "anchors" / "A02_End.jpg")])

    cfg = {
        "project": {
            "name": "Wake Test",
            "fps": 24,
            "total_duration": 6.0,
            "master_audio": "audio/master.wav",
            "stems": {"master": "audio/master.wav"},
            "directories": {"anchors": "work/anchors", "renders": "work/renders", "trimmed": "work/trimmed", "review_strips": "work/strips"},
            "auto_critique": {"max_scene_retries": 2, "max_anchor_retries": 3},
        },
        "models": {"default_video_renderer": 1},
        "characters": {"hero": {"display_name": "Hero", "physical_traits": "coat"}},
        "anchors": [
            {"filename": "A01_Start.jpg", "prompt": "Strictly monochrome film shot of @hero"},
            {"filename": "A02_End.jpg", "prompt": "Strictly greyscale hall"},
        ],
        "scenes": [
            {
                "id": "S01", "start": 0.0, "end": 3.0, "mode": "solo", "stem": "master",
                "anchor": "A01_Start.jpg", "anchor_end": "A02_End.jpg",
                "prompt": "Medium shot of @hero moving slowly",
                "critique_checks": [{"q": "Is the face undistorted?", "expect": "yes"}],
                "filters": {"monochrome": True},
            },
        ],
    }
    cfg_path = pdir / f"{slug}.json"
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return pdir, cfg_path


class _DummyHandler(StudioRequestHandler):
    def __init__(self, method: str, path: str, body_dict: dict | None = None, headers: dict | None = None):
        self.command = method
        self.path = path
        raw = json.dumps(body_dict).encode("utf-8") if body_dict is not None else b""
        hdrs = {"Content-Length": str(len(raw)), "Content-Type": "application/json"} if body_dict is not None else {}
        if headers:
            hdrs.update(headers)
        self.headers = hdrs
        self.rfile = io.BytesIO(raw)
        self.wfile = io.BytesIO()
        self.status = None
        self.resp_headers = {}

    def send_response(self, status, message=None): self.status = int(status)
    def send_header(self, k, v): self.resp_headers[k] = v
    def end_headers(self): pass
    def send_error(self, code, message=None, explain=None): self.status = int(code)
    def json_body(self): return json.loads(self.wfile.getvalue().decode("utf-8"))


class _IsolateLocalConfig:
    """Redirects fal_catalog local_config reads/writes into a temp file for test isolation."""
    def __init__(self, cfg_file: Path):
        self.cfg_file = cfg_file
        self._patches = []

    def __enter__(self):
        self._patches = [
            mock.patch.object(fal_catalog, "_find_local_config_path", return_value=self.cfg_file),
            mock.patch.object(fal_catalog, "_candidate_secret_config_paths", return_value=[self.cfg_file] if self.cfg_file.is_file() else []),
            mock.patch.object(fal_catalog, "find_local_config", side_effect=lambda *_: json.loads(self.cfg_file.read_text(encoding="utf-8")) if self.cfg_file.is_file() else {}),
        ]
        for p in self._patches:
            p.__enter__()
        return self

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.__exit__(*exc)


class TestAutoCritiqueWake(unittest.TestCase):
    def test_01_take_targeted_critique_dense_strip_and_summary_excludes_review_state(self):
        with tempfile.TemporaryDirectory() as td:
            pdir, cfg_path = _seed_project(Path(td), slug="take_proj")
            ctx = ProjectContext(cfg_path)
            wav = pdir / "audio" / "master.wav"
            out_name = critique.resolve_scene_clip(ctx, ctx.scenes[0])[2]
            active_mp4 = ctx.renders_dir / f"{out_name}.mp4"
            st = ctx.load_state_hashes()

            # Take 1 (active): clean monochrome test pattern
            _make_clip(active_mp4, wav, "testsrc=s=320x180:r=24:d=3,hue=s=0")
            t1 = takes.after_scene_render(ctx, {**ctx.scenes[0], "seed": 111}, None, out_name, active_mp4, "h111111111111", {"seed": 111}, 1.0, st)
            self.assertTrue(t1["_activated"])

            # Take 2 (vaulted, non-active): vibrant color clip violating monochrome filter
            _make_clip(active_mp4, wav, "testsrc=s=320x180:r=24:d=3")
            t2 = takes.after_scene_render(ctx, {**ctx.scenes[0], "seed": 222}, None, out_name, active_mp4, "h222222222222", {"seed": 222}, 1.1, st, preserve_existing_active=True)
            self.assertFalse(t2["_activated"])
            t1_id, t2_id = t1["take_id"], t2["take_id"]

            r1 = critique.critique_scene(ctx, "S01", force=True, sheet=True, take_id=t1_id)
            self.assertEqual(r1.get("take_id"), t1_id)
            self.assertFalse(any(i["code"] == "color_leak" for i in (r1.get("tier0") or {}).get("issues") or []))

            # Critique Take 2 with dense_strip=True -> inspects vaulted Take 2 & writes dense strip without clobbering active Take 1
            r2 = critique.critique_scene(ctx, "S01", force=True, sheet=True, take_id=t2_id, dense_strip=True)
            self.assertEqual(r2.get("take_id"), t2_id)
            self.assertTrue(any(i["code"] == "color_leak" for i in (r2.get("tier0") or {}).get("issues") or []))
            strip_p = critique_takes.review_strip_path(ctx, "S01", take_id=t2_id)
            self.assertTrue(strip_p.is_file())
            self.assertGreater(strip_p.stat().st_size, 1500)

            full_doc = critique.load_scene_critique(ctx, "S01")
            self.assertEqual(critique_takes.take_id_from_key(full_doc.get("take_key")), t1_id)
            self.assertIn(t2_id, full_doc.get("by_take") or {})

            # Apply Tier 1 onto vaulted Take 2 -> updates by_take[t2_id], keeps Take 1 active top-level untouched
            merged = critique_takes.apply_tier1_to_doc(
                full_doc, sid="S01", target_take_id=t2_id, target_take_key=r2["take_key"],
                tier1_payload={"model": "Qwen3-VL-4B-Instruct", "checked_at": time.time(), "take_key": r2["take_key"], "checks": [{"q": "bad?", "expect": "no", "answer": "yes", "p_yes": 0.9, "passed": False}]},
                same_key_fn=critique.same_take_key,
            )
            critique.save_scene_critique(ctx, "S01", merged)
            reloaded = critique.load_scene_critique(ctx, "S01")
            self.assertIsNone(reloaded.get("tier1"))
            self.assertEqual(len((reloaded["by_take"][t2_id].get("tier1") or {}).get("checks") or []), 1)

            # review_state.json in work/critique must never pollute summarize_all_scenes or _collect_issue_briefs
            server_agent_wake.save_review_state(pdir, {"version": 1, "unreviewed_takes": [{"kind": "scene", "id": "S01", "take_id": t2_id}]})
            summary_all = critique.summarize_all_scenes(pdir)
            self.assertEqual(list(summary_all.keys()), ["S01"])
            briefs = server_critique._collect_issue_briefs(ctx)
            self.assertNotIn("REVIEW_STATE", briefs)

    def test_02_scaled_timestamps_and_worst_frame_vlm_scoring(self):
        ts = critique_takes.compute_scaled_sample_timestamps(
            10.0, chunk_bounds=[("c01", 0.0, 5.0), ("c02", 5.0, 10.0)], issues=[{"t0": 6.8}],
        )
        self.assertGreater(len(ts), 5)
        self.assertLessEqual(len(ts), 24)
        self.assertTrue(any(abs(t - 6.8) < 0.5 for t in ts))

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fdir = tmp / "frames"
            fdir.mkdir(parents=True, exist_ok=True)
            frames = []
            for idx in range(6):
                fp = fdir / f"f{idx}.jpg"
                _ff(["-f", "lavfi", "-i", "color=c=gray:s=64x64:d=0.1", "-frames:v", "1", str(fp)])
                frames.append(str(fp))

            probs_by_q = {
                "Is there an unwanted second person?": [0.05, 0.05, 0.92, 0.05, 0.05, 0.05],
                "Is anyone wearing earrings?": [0.05, 0.05, 0.92, 0.05, 0.05, 0.05],
                "Are teeth clearly visible?": [0.05, 0.85, 0.82, 0.78, 0.05, 0.05],
                "Is the lighting consistent?": [0.9, 0.9, 0.9, 0.9, 0.1, 0.9],
                "Are both hands intact?": [0.9, 0.1, 0.1, 0.1, 0.1, 0.1],
            }
            call_idx: dict[str, int] = {}

            class _FakeVLM:
                def __init__(self, *_a, **_kw):
                    self.model_name = "Fake-VLM"
                    self.model_folder = "Fake-VLM"
                    self.device = "cpu"
                    self._vis_cache = {}
                def ask(self, _imgs, q):
                    i = call_idx.get(q, 0)
                    call_idx[q] = i + 1
                    arr = probs_by_q[q]
                    py = arr[min(i, len(arr) - 1)]
                    return {"answer": "yes" if py >= 0.5 else "no", "p_yes": py}
                def close(self):
                    pass

            out_json = tmp / "out.json"
            job = {
                "wgp_root": str(tmp),
                "items": [{
                    "key": "S01", "kind": "scene", "frames": frames,
                    "frame_times": [0.5, 1.5, 2.5, 3.5, 4.5, 5.5],
                    "checks": [
                        {"q": "Is there an unwanted second person?", "expect": "no", "source": "quality"},
                        {"q": "Is anyone wearing earrings?", "expect": "no", "source": "negative_prompt"},
                        {"q": "Are teeth clearly visible?", "expect": "no", "source": "negative_prompt"},
                        {"q": "Is the lighting consistent?", "expect": "yes"},
                        {"q": "Are both hands intact?", "expect": "yes"},
                    ],
                }],
            }
            with mock.patch.object(critique_vlm, "_LocalVLM", _FakeVLM), \
                 mock.patch.object(critique_vlm, "_load_images", side_effect=lambda ps: list(ps)):
                res = critique_vlm.run_job(job, out_json)

            chks = {c["q"]: c for c in res["results"][0]["checks"]}
            # Structural quality check fails on 1 bad frame (0.92) even though mean is low
            c_no = chks["Is there an unwanted second person?"]
            self.assertFalse(c_no["passed"])
            self.assertEqual(c_no["worst_p_yes"], 0.92)
            self.assertEqual(c_no["frame_ts"], 2.5)
            # 1-frame 4B noise on negative_prompt fine detail does NOT false-fail; >=35% multi-frame hit DOES fail
            self.assertTrue(chks["Is anyone wearing earrings?"]["passed"])
            self.assertFalse(chks["Are teeth clearly visible?"]["passed"])
            # Sustained >= 60% passes with 1 brief dip; transient 1/6 fails
            self.assertTrue(chks["Is the lighting consistent?"]["passed"])
            self.assertFalse(chks["Are both hands intact?"]["passed"])

            # Verify checklist builder never maps "frozen steam" to "no steam" or duplicates inverse glowing eye checks
            sc_robot = {
                "prompt": "Medium shot of @robot in swirling steam",
                "negative_prompt": "frozen steam, static fog, dark unlit eyes, teeth",
                "filters": {"monochrome": True},
            }
            chars_robot = {"robot": {"physical_traits": "glowing white metallic eyes"}}
            qs_robot = {c["q"] for c in critique_vlm.build_scene_checklist(sc_robot, chars_robot)}
            self.assertIn("Are the robot's eyes glowing?", qs_robot)
            self.assertNotIn("Are the robot's eyes dark and unlit?", qs_robot)
            self.assertNotIn("Is there steam or smoke in the frame?", qs_robot)

    def test_03_agent_wake_dpapi_redaction_filtering_dedupe_retries_and_rearm(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            pdir, cfg_path = _seed_project(tmp, slug="wake_unit")
            local_cfg = tmp / "local_config.json"
            orig_p, orig_b = server.PROJECTS_DIR, server.BACKUP_DIR
            server.PROJECTS_DIR = tmp / "projects"
            server.BACKUP_DIR = tmp / "backup"
            server.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
            secret = "csrf-super-secret-998877"
            try:
                with _IsolateLocalConfig(local_cfg):
                    st = server_agent_wake.save_wake_arm(
                        server, conversation_id="conv-1234567890", ls_address="127.0.0.1:41234",
                        csrf_token=secret, proj_dir=pdir, slug="wake_unit",
                    )
                    self.assertTrue(st["linked"])
                    self.assertFalse(st["enabled"])
                    self.assertEqual(st["state"], "disabled")
                    self.assertNotIn(secret, json.dumps(st))

                    raw_local = json.loads(local_cfg.read_text(encoding="utf-8"))
                    if fal_catalog.dpapi_is_supported():
                        self.assertTrue(raw_local.get("agent_csrf_dpapi"))
                        self.assertNotIn("agent_csrf_plain", raw_local)
                        self.assertNotIn(secret, local_cfg.read_text(encoding="utf-8"))

                    st_on = server_agent_wake.set_wake_enabled(server, True, proj_dir=pdir, slug="wake_unit")
                    self.assertEqual(st_on["state"], "armed")

                    # Ignore non-local backends; accept local take
                    self.assertFalse(server_agent_wake.record_completed_local_take(server, pdir, "wake_unit", kind="scene", target_id="S01", take_id="t_fal", backend="fal"))
                    self.assertFalse(server_agent_wake.record_completed_local_take(server, pdir, "wake_unit", kind="scene", target_id="S01", take_id="t_mm", backend="minimax"))
                    self.assertTrue(server_agent_wake.record_completed_local_take(server, pdir, "wake_unit", kind="scene", target_id="S01", take_id="t_loc1", backend="local"))

                    wakes: list[tuple[str, str, str, str]] = []
                    server._allow_agent_wake_in_tests = True
                    server._agent_wake_sender = lambda cid, lsa, tk, msg: wakes.append((cid, lsa, tk, msg))

                    # Local GPU busy blocks wake
                    server.engine_workers["local"]["running"] = True
                    self.assertEqual(server_agent_wake.maybe_wake_after_batch(server, pdir, "wake_unit")["reason"], "local_busy")
                    server.engine_workers["local"]["running"] = False

                    # Idle wake fires once with digest and suppresses immediate repeat
                    w1 = server_agent_wake.maybe_wake_after_batch(server, pdir, "wake_unit")
                    self.assertTrue(w1["woken"])
                    self.assertEqual(len(wakes), 1)
                    self.assertTrue(wakes[0][3].startswith("MVG_BATCH_QA_WAKE "))
                    w2 = server_agent_wake.maybe_wake_after_batch(server, pdir, "wake_unit")
                    self.assertFalse(w2["woken"])
                    self.assertEqual(w2["reason"], "already_woken_for_batch")

                    # Mark retries up to limit=2 -> escalates to needs_human_review
                    server_agent_wake.mark_takes_reviewed(pdir, [{"kind": "scene", "id": "S01", "take_id": "t_loc1", "status": "retrying", "reason": "glitch"}], srv=server, slug="wake_unit")
                    r_mid = server_agent_wake.mark_takes_reviewed(pdir, [{"kind": "scene", "id": "S01", "take_id": "t_loc2", "status": "retrying", "reason": "still glitchy"}], srv=server, slug="wake_unit")
                    self.assertEqual(r_mid["scene_retries"]["S01"], 2)
                    self.assertIn("scene:S01", r_mid["needs_human_review"])

                    # New local take + failing sender transitions to needs_rearm
                    time.sleep(0.02)
                    self.assertTrue(server_agent_wake.record_completed_local_take(server, pdir, "wake_unit", kind="scene", target_id="S01", take_id="t_loc3", backend="local"))
                    def _boom(*_a): raise RuntimeError("LS unreachable")
                    server._agent_wake_sender = _boom
                    w_fail = server_agent_wake.maybe_wake_after_batch(server, pdir, "wake_unit")
                    self.assertEqual(w_fail["reason"], "needs_rearm")
                    self.assertEqual(server_agent_wake.sanitize_wake_status(pdir, "wake_unit")["state"], "needs_rearm")
            finally:
                server._allow_agent_wake_in_tests = False
                server._agent_wake_sender = None
                server.engine_workers["local"]["running"] = False
                server.PROJECTS_DIR = orig_p
                server.BACKUP_DIR = orig_b

    def test_04_http_wake_take_critique_and_409_stale_save_guard(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            pdir, cfg_path = _seed_project(tmp, slug="http_wake")
            local_cfg = tmp / "local_config.json"
            orig_p, orig_b = server.PROJECTS_DIR, server.BACKUP_DIR
            server.PROJECTS_DIR = tmp / "projects"
            server.BACKUP_DIR = tmp / "backup"
            server.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
            try:
                with _IsolateLocalConfig(local_cfg):
                    # Wake endpoints
                    h_arm = _DummyHandler("POST", "/api/agent/wake/arm", {"conversation_id": "c-1234", "ls_address": "127.0.0.1:9999", "csrf_token": "tok-xyz", "slug": "http_wake"})
                    StudioRequestHandler.do_POST(h_arm)
                    self.assertEqual(h_arm.status, 200)

                    h_tog = _DummyHandler("POST", "/api/agent/wake/toggle", {"enabled": True, "slug": "http_wake"})
                    StudioRequestHandler.do_POST(h_tog)
                    self.assertEqual(h_tog.status, 200)
                    self.assertEqual(h_tog.json_body()["state"], "armed")

                    h_get = _DummyHandler("GET", "/api/agent/wake?slug=http_wake")
                    StudioRequestHandler.do_GET(h_get)
                    self.assertEqual(h_get.status, 200)
                    self.assertNotIn("tok-xyz", h_get.wfile.getvalue().decode("utf-8"))

                    # Take-targeted critique GET & POST
                    ctx = ProjectContext(cfg_path)
                    out_name = critique.resolve_scene_clip(ctx, ctx.scenes[0])[2]
                    mp4 = ctx.renders_dir / f"{out_name}.mp4"
                    st = ctx.load_state_hashes()
                    _make_clip(mp4, pdir / "audio" / "master.wav", "testsrc=s=320x180:r=24:d=3,hue=s=0")
                    t1 = takes.after_scene_render(ctx, ctx.scenes[0], None, out_name, mp4, "h_take_a", {"seed": 1}, 1.0, st)
                    _make_clip(mp4, pdir / "audio" / "master.wav", "testsrc=s=320x180:r=24:d=3")
                    t2 = takes.after_scene_render(ctx, ctx.scenes[0], None, out_name, mp4, "h_take_b", {"seed": 2}, 1.0, st, preserve_existing_active=True)

                    hc1 = _DummyHandler("GET", f"/api/project/http_wake/critique/S01?take_id={t2['take_id']}")
                    StudioRequestHandler.do_GET(hc1)
                    self.assertEqual(hc1.status, 200)
                    self.assertEqual(hc1.json_body()["take_id"], t2["take_id"])
                    self.assertTrue(hc1.json_body()["summary"]["high"] >= 1)

                    hc2 = _DummyHandler("GET", f"/api/project/http_wake/critique/S01?compute=0&take_id={t1['take_id']}")
                    StudioRequestHandler.do_GET(hc2)
                    self.assertEqual(hc2.status, 200)
                    self.assertIsNone(hc2.json_body()["critique"])

                    vlm_calls: list[dict] = []
                    with mock.patch.object(critique_vlm, "find_wgp_python", return_value=Path(sys.executable)), \
                         mock.patch.object(critique_vlm, "find_wgp_root", return_value=tmp / "wgp"), \
                         mock.patch.object(critique_vlm, "run_vlm_critique", side_effect=lambda *a, **kw: (vlm_calls.append(kw), {"updated_scenes": ["S01"], "model": "Fake", "elapsed": 0.1})[1]):
                        hv_force = _DummyHandler("POST", "/api/project/http_wake/critique/run", {"scene_id": "S01", "force": True, "run_vlm": True, "sync": True})
                        StudioRequestHandler.do_POST(hv_force)
                        self.assertEqual(hv_force.status, 200)
                        self.assertEqual(len(vlm_calls), 1)
                        self.assertTrue(vlm_calls[0].get("force"))

                    # 409 Conflict guard on PUT /api/project/<slug> with stale X-Expected-Mtime
                    hp_get = _DummyHandler("GET", "/api/project/http_wake")
                    StudioRequestHandler.do_GET(hp_get)
                    self.assertEqual(hp_get.status, 200)
                    pg = hp_get.json_body()
                    mt0 = pg["config_mtime"]
                    doc = pg["data"]

                    doc["project"]["name"] = "Stale Write"
                    hp_stale = _DummyHandler("PUT", "/api/project/http_wake", doc, headers={"X-Expected-Mtime": str(mt0 - 5.0)})
                    StudioRequestHandler.do_PUT(hp_stale)
                    self.assertEqual(hp_stale.status, 409)
                    self.assertTrue(hp_stale.json_body().get("conflict"))

                    doc["project"]["name"] = "Fresh Write"
                    hp_ok = _DummyHandler("PUT", "/api/project/http_wake", doc, headers={"X-Expected-Mtime": str(mt0)})
                    StudioRequestHandler.do_PUT(hp_ok)
                    self.assertEqual(hp_ok.status, 200)
                    self.assertEqual(json.loads(cfg_path.read_text(encoding="utf-8"))["project"]["name"], "Fresh Write")
            finally:
                server.PROJECTS_DIR = orig_p
                server.BACKUP_DIR = orig_b

    def test_05_studio_api_cli_wake_commands(self):
        import studio_api
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            pdir, cfg_path = _seed_project(tmp, slug="cli_wake")
            local_cfg = tmp / "local_config.json"
            orig_p, orig_b = server.PROJECTS_DIR, server.BACKUP_DIR
            server.PROJECTS_DIR = tmp / "projects"
            server.BACKUP_DIR = tmp / "backup"
            server.BACKUP_DIR.mkdir(parents=True, exist_ok=True)

            def _fake_req(method: str, path: str, body=None, timeout: int = 20):
                pay = json.loads(body.decode("utf-8")) if isinstance(body, bytes) else body
                h = _DummyHandler(method, path, pay)
                if method == "GET":
                    StudioRequestHandler.do_GET(h)
                elif method == "POST":
                    StudioRequestHandler.do_POST(h)
                elif method == "PUT":
                    StudioRequestHandler.do_PUT(h)
                return h.json_body()

            env_patch = {
                "ANTIGRAVITY_CONVERSATION_ID": "conv-cli-99887766",
                "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:43210",
                "ANTIGRAVITY_CSRF_TOKEN": "cli-secret-tok",
            }
            try:
                with _IsolateLocalConfig(local_cfg), mock.patch.dict("os.environ", env_patch), mock.patch.object(studio_api, "_req", side_effect=_fake_req):
                    self.assertEqual(studio_api.main(["arm-wake", "cli_wake"]), 0)
                    self.assertEqual(studio_api.main(["wake-toggle", "cli_wake", "on"]), 0)
                    self.assertEqual(studio_api.main(["wake-status", "cli_wake"]), 0)
                    rev_file = tmp / "reviewed.json"
                    rev_file.write_text(json.dumps([{"kind": "scene", "id": "S01", "take_id": "t1", "status": "ok"}]), encoding="utf-8")
                    self.assertEqual(studio_api.main(["mark-reviewed", "cli_wake", str(rev_file)]), 0)
                    st = server_agent_wake.sanitize_wake_status(pdir, "cli_wake")
                    self.assertTrue(st["linked"])
                    self.assertTrue(st["enabled"])
                    self.assertEqual(studio_api.main(["disarm-wake", "cli_wake"]), 0)
                    self.assertFalse(server_agent_wake.sanitize_wake_status(pdir, "cli_wake")["linked"])
            finally:
                server.PROJECTS_DIR = orig_p
                server.BACKUP_DIR = orig_b

    def test_06_queue_poll_auto_kicks_idle_vlm_drain_on_stranded_items(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            pdir, cfg_path = _seed_project(tmp, slug="kick_vlm")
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
                    d["tier1"] = {"model": "Qwen3-VL-4B-Instruct", "checked_at": time.time(), "take_key": d["take_key"], "checks": [{"q": "Is the face undistorted?", "expect": "yes", "answer": "yes", "p_yes": 0.99, "passed": True}]}
                    d["tier1_pending"] = False
                    critique.save_scene_critique(ctx, sid, d)
                return {"updated_scenes": list(scene_ids or []), "model": "Qwen3-VL-4B-Instruct", "elapsed": 0.1, "results": []}

            try:
                ctx = ProjectContext(cfg_path)
                out_name = critique.resolve_scene_clip(ctx, ctx.scenes[0])[2]
                mp4 = ctx.renders_dir / f"{out_name}.mp4"
                _make_clip(mp4, pdir / "audio" / "master.wav", "testsrc=s=320x180:r=24:d=3,hue=s=0")
                critique.critique_scene(ctx, "S01", force=True)
                server_critique._last_auto_vlm_kick.clear()
                server_critique._auto_vlm_cooldown_until.clear()

                with mock.patch.object(critique_vlm, "find_wgp_root", return_value=tmp / "wgp"), \
                     mock.patch.object(critique_vlm, "find_wgp_python", return_value=Path(sys.executable)), \
                     mock.patch.object(critique_vlm, "run_vlm_critique", side_effect=_fake_vlm), \
                     mock.patch.object(server_critique, "_external_gpu_busy", return_value=False):
                    hq = _DummyHandler("GET", "/api/project/kick_vlm/queue")
                    StudioRequestHandler.do_GET(hq)
                    self.assertEqual(hq.status, 200)
                    deadline = time.time() + 5.0
                    while time.time() < deadline and not calls:
                        time.sleep(0.05)
                    time.sleep(0.1)
                    self.assertEqual(calls, [["S01"]])
                    self.assertFalse(critique.load_scene_critique(ctx, "S01")["tier1_pending"])
            finally:
                server._allow_auto_vlm_in_tests = False
                server_critique._last_auto_vlm_kick.clear()
                server_critique._auto_vlm_cooldown_until.clear()
                server.PROJECTS_DIR = orig_p
                server.BACKUP_DIR = orig_b

    def test_07_direct_agy_preferred_and_manual_vlm_post_wake(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            bat = tmp / "agentapi.bat"
            exe = tmp / "agy.exe"
            bat.write_text("@echo off\n", encoding="utf-8")
            exe.write_bytes(b"MZ")
            with mock.patch.object(server_agent_wake, "_AGY_FALLBACK_EXE", exe), \
                 mock.patch.object(server_agent_wake, "_AGENTAPI_FALLBACK_BAT", bat), \
                 mock.patch("shutil.which", side_effect=lambda name: str(bat) if "agentapi" in name else None):
                self.assertEqual(server_agent_wake._find_agentapi_cmd(), [str(exe), "agentapi"])

            pdir, cfg_path = _seed_project(tmp, slug="manual_vlm_wake")
            local_cfg = tmp / "local_config.json"
            orig_p, orig_b = server.PROJECTS_DIR, server.BACKUP_DIR
            server.PROJECTS_DIR = tmp / "projects"
            server.BACKUP_DIR = tmp / "backup"
            server.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
            wakes: list[str] = []
            try:
                with _IsolateLocalConfig(local_cfg):
                    server_agent_wake.save_wake_arm(
                        server, conversation_id="conv-manual-1", ls_address="127.0.0.1:41234",
                        csrf_token="tok-manual", proj_dir=pdir, slug="manual_vlm_wake",
                    )
                    server_agent_wake.set_wake_enabled(server, True, proj_dir=pdir, slug="manual_vlm_wake")
                    server._allow_agent_wake_in_tests = True
                    server._agent_wake_sender = lambda _c, _l, _t, msg: wakes.append(msg)

                    ctx = ProjectContext(cfg_path)
                    out_name = critique.resolve_scene_clip(ctx, ctx.scenes[0])[2]
                    mp4 = ctx.renders_dir / f"{out_name}.mp4"
                    _make_clip(mp4, pdir / "audio" / "master.wav", "testsrc=s=320x180:r=24:d=3,hue=s=0")
                    server_agent_wake.record_completed_local_take(
                        server, pdir, "manual_vlm_wake", kind="scene", target_id="S01", take_id="t_man", out_name=out_name, backend="local",
                    )
                    with mock.patch.object(critique_vlm, "find_wgp_python", return_value=Path(sys.executable)), \
                         mock.patch.object(critique_vlm, "find_wgp_root", return_value=tmp / "wgp"), \
                         mock.patch.object(critique_vlm, "run_vlm_critique", return_value={"updated_scenes": ["S01"], "model": "Fake", "elapsed": 0.1}):
                        hp = _DummyHandler("POST", "/api/project/manual_vlm_wake/critique/run", {"scene_id": "S01", "force": True, "run_vlm": True})
                        StudioRequestHandler.do_POST(hp)
                        self.assertEqual(hp.status, 200)
                        deadline = time.time() + 5.0
                        while time.time() < deadline and not wakes:
                            time.sleep(0.05)
                        self.assertEqual(len(wakes), 1)
                        self.assertTrue(wakes[0].startswith("MVG_BATCH_QA_WAKE "))
                        time.sleep(0.15)  # allow post-wake state persistence to close before Windows temp cleanup
            finally:
                server._allow_agent_wake_in_tests = False
                server._agent_wake_sender = None
                server.PROJECTS_DIR = orig_p
                server.BACKUP_DIR = orig_b

    def test_08_vault_mtime_bump_does_not_strand_vlm_queue(self):
        # Vaulted takes with identical take_id + size remain matching across mtime shifts; non-vaulted file: keys still check mtime
        self.assertTrue(critique.same_take_key("take_abc123:34437618:1796164815", "take_abc123:34437618:1796168272"))
        self.assertFalse(critique.same_take_key("take_abc123:34437618:1796164815", "take_abc123:99999999:1796164815"))
        self.assertFalse(critique.same_take_key("take_abc123:34437618:1796164815", "take_def456:34437618:1796164815"))
        self.assertTrue(critique.same_take_key("file:34437618:1796164815", "take_abc123:34437618:1796164815"))
        self.assertFalse(critique.same_take_key("file:34437618:1796164815", "file:34437618:1796168272"))

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            pdir, cfg_path = _seed_project(tmp, slug="mtime_vlm")
            orig_p, orig_b = server.PROJECTS_DIR, server.BACKUP_DIR
            server.PROJECTS_DIR = tmp / "projects"
            server.BACKUP_DIR = tmp / "backup"
            server.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
            calls: list[list[str]] = []

            def _fake_vlm(ctx_in, scene_ids=None, **_kw):
                calls.append(list(scene_ids or []))
                for sid in (scene_ids or []):
                    cur = critique.load_scene_critique(ctx_in, sid)
                    merged = critique_takes.apply_tier1_to_doc(
                        cur, sid=sid, target_take_id=cur.get("take_id"), target_take_key=cur.get("take_key") or "",
                        tier1_payload={"model": "Fake", "checked_at": time.time(), "take_key": cur.get("take_key") or "", "checks": []},
                        same_key_fn=critique.same_take_key,
                    )
                    critique.save_scene_critique(ctx_in, sid, merged)
                return {"updated_scenes": list(scene_ids or []), "model": "Fake", "elapsed": 0.1}

            try:
                ctx = ProjectContext(cfg_path)
                out_name = critique.resolve_scene_clip(ctx, ctx.scenes[0])[2]
                mp4 = ctx.renders_dir / f"{out_name}.mp4"
                st = ctx.load_state_hashes()
                _make_clip(mp4, pdir / "audio" / "master.wav", "testsrc=s=320x180:r=24:d=3,hue=s=0")
                tk = takes.after_scene_render(ctx, ctx.scenes[0], None, out_name, mp4, "h_mtime_1", {"seed": 1}, 1.0, st)
                critique.critique_scene(ctx, "S01", force=True, take_id=tk["take_id"])

                # Bump mtime on the vaulted clip (same take_id + size) -> must stay eligible and drain via idle VLM
                vault_mp4 = ctx.renders_dir / tk["vault_rel_mp4"]
                new_t = vault_mp4.stat().st_mtime + 1234
                import os as _os
                _os.utime(vault_mp4, (new_t, new_t))

                server._allow_auto_vlm_in_tests = True
                server_critique._last_auto_vlm_kick.clear()
                server_critique._auto_vlm_cooldown_until.clear()
                with mock.patch.object(critique_vlm, "find_wgp_root", return_value=tmp / "wgp"), \
                     mock.patch.object(critique_vlm, "find_wgp_python", return_value=Path(sys.executable)), \
                     mock.patch.object(critique_vlm, "run_vlm_critique", side_effect=_fake_vlm), \
                     mock.patch.object(server_critique, "_external_gpu_busy", return_value=False):
                    q_items = server_critique.get_vlm_queue_items(server, "mtime_vlm", ctx=ctx)
                    self.assertEqual([x["scene_id"] for x in q_items], ["S01"])
                    server_critique.schedule_idle_vlm_drain(server, cfg_path, "mtime_vlm")
                    deadline = time.time() + 5.0
                    while time.time() < deadline and not calls:
                        time.sleep(0.05)
                    time.sleep(0.1)
                    self.assertEqual(calls, [["S01"]])
                    self.assertFalse(critique.load_scene_critique(ctx, "S01")["tier1_pending"])

                    # A deleted clip whose critique still says tier1_pending must NOT appear as a ghost item in get_vlm_queue_items
                    doc = critique.load_scene_critique(ctx, "S01")
                    doc["tier1"] = None
                    doc["tier1_pending"] = True
                    doc["by_take"][tk["take_id"]]["tier1"] = None
                    doc["by_take"][tk["take_id"]]["tier1_pending"] = True
                    critique.save_scene_critique(ctx, "S01", doc)
                    vault_mp4.unlink()
                    if mp4.is_file():
                        mp4.unlink()
                    self.assertEqual(server_critique.get_vlm_queue_items(server, "mtime_vlm", ctx=ctx), [])
            finally:
                server._allow_auto_vlm_in_tests = False
                server_critique._last_auto_vlm_kick.clear()
                server_critique._auto_vlm_cooldown_until.clear()
                server.PROJECTS_DIR = orig_p
                server.BACKUP_DIR = orig_b

    def test_09_vlm_checklist_accuracy_rules(self):
        chars = {
            "maria": {"kind": "character", "looks": {"default": {"tag": "@maria"}}},
            "tower": {"kind": "object", "looks": {"default": {"tag": "@tower"}}},
        }
        # 1. Obsolete musician/guitar negative checks are never emitted
        sc_gong = {
            "prompt": "Strictly monochrome shot of @maria striking a giant alarm gong",
            "negative_prompt": "musicians, band, guitars, drums, musical instruments, crowd",
            "filters": {"monochrome": True},
        }
        qs_gong = {c["q"] for c in critique_vlm.build_scene_checklist(sc_gong, chars)}
        self.assertNotIn("Are musicians or musical instruments visible?", qs_gong)
        self.assertIn("Is a crowd of people visible?", qs_gong)

        # 2. Crowd check skipped when positive prompt wants a crowd or negative only qualifies crowd
        sc_aisle = {
            "prompt": "Vivid full-color dolly down an aisle of diverse citizens toward @maria",
            "negative_prompt": "all bald crowd, exclusively male crowd, earrings",
        }
        qs_aisle = {c["q"] for c in critique_vlm.build_scene_checklist(sc_aisle, chars)}
        self.assertNotIn("Is a crowd of people visible?", qs_aisle)
        self.assertIn("Is anyone wearing earrings?", qs_aisle)
        self.assertIn("Is the image in full color?", qs_aisle)

        # 3. Transitional mono<->color / selective_color_crt scenes skip whole-clip "full color" check
        sc_morph = {
            "prompt": "Continuous metamorphosis from dark lab rings into golden sunlit atrium",
            "negative_prompt": "watermark",
        }
        self.assertNotIn("Is the image in full color?", {c["q"] for c in critique_vlm.build_scene_checklist(sc_morph, chars)})
        sc_crt = {
            "prompt": "Golden tower skyline pulling back into CRT console",
            "filters": {"selective_color_crt": {"start_sec": 4.25}},
        }
        self.assertNotIn("Is the image in full color?", {c["q"] for c in critique_vlm.build_scene_checklist(sc_crt, chars)})

        # 4. Boundary anchor character detection: pure skyline anchor uses location/architecture wording, character anchor uses character/clothing wording
        anc_skyline = {"prompt": "Wide aerial vista of @tower and skyscrapers (strictly NO foreground person, NO woman on a balcony)"}
        anc_hero = {"prompt": "Medium shot of @maria standing on the sunlit marble balcony"}
        self.assertFalse(critique_vlm._anchor_has_character(anc_skyline, chars))
        self.assertTrue(critique_vlm._anchor_has_character(anc_hero, chars))


if __name__ == "__main__":
    unittest.main()
