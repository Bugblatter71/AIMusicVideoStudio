"""Offline integration tests for two-PC Remote Wan2GP (daemon, RemoteWgpSession, scheduler & OOM failover)."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import queue
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


class _MockEvents:
    def __init__(self, items):
        self._q: queue.Queue = queue.Queue()
        for it in items:
            self._q.put(it)
        self._done = object()

    def close(self):
        self._q.put(self._done)

    def iter_with_heartbeats(self, timeout=0.1):
        while True:
            try:
                it = self._q.get(timeout=timeout)
            except queue.Empty:
                yield None
                continue
            if it is self._done:
                break
            yield it


class _MockWgpHandle:
    def __init__(self, out_dir: Path, task_cfg: dict, mode: str = "ok"):
        self.events = _MockEvents([])
        self._cancel = threading.Event()
        self._done = threading.Event()
        self._res = None

        def _run():
            try:
                if mode == "oom":
                    self.events._q.put(SimpleNamespace(kind="error", data=SimpleNamespace(message="CUDA out of memory")))
                    self._res = SimpleNamespace(success=False, generated_files=[], errors=[SimpleNamespace(message="CUDA out of memory")])
                    return
                total = 6 if mode == "slow" else 3
                for step in range(1, total + 1):
                    if self._cancel.is_set():
                        self._res = SimpleNamespace(success=False, generated_files=[], errors=[SimpleNamespace(message="Cancelled")])
                        return
                    self.events._q.put(SimpleNamespace(
                        kind="progress",
                        data=SimpleNamespace(
                            phase="Denoising", raw_phase=f"Denoising {step}/{total}",
                            status=f"Step {step}/{total}", current_step=step, total_steps=total,
                            window_index=1, window_count=1, progress=round(100.0 * step / total, 1),
                        ),
                    ))
                    time.sleep(0.08 if mode == "slow" else 0.01)
                ext = ".jpg" if int(task_cfg.get("image_mode", 0) or 0) == 1 else ".mp4"
                out_file = out_dir / f"mock_{task_cfg.get('output_filename', 'out')}{ext}"
                img_s = task_cfg.get("image_start")
                if img_s:
                    assert Path(img_s).is_file(), f"Hydrated image_start missing: {img_s}"
                out_file.write_bytes(b"FAKE_MEDIA_OUTPUT_" + str(task_cfg.get("seed", 0)).encode("ascii"))
                self._res = SimpleNamespace(success=True, generated_files=[str(out_file)], errors=[])
            finally:
                self._done.set()
                self.events.close()

        threading.Thread(target=_run, daemon=True).start()

    def cancel(self):
        self._cancel.set()

    def result(self):
        self._done.wait(timeout=5.0)
        return self._res


class _MockWgpSession:
    def __init__(self, out_dir: Path, mode: str = "ok"):
        self.out_dir = out_dir
        self.mode = mode
        self.submitted: list[dict] = []

    def get_default_settings(self, model_type: str) -> dict:
        return {"model_type": model_type, "num_inference_steps": 8, "custom_settings": {}}

    def submit_task(self, cfg: dict):
        self.submitted.append(dict(cfg))
        return _MockWgpHandle(self.out_dir, cfg, mode=self.mode)

    def run_media_postprocessing(self, video_path: str, **kwargs):
        assert Path(video_path).is_file()
        if self.mode == "slow":
            time.sleep(0.25)
        out_p = self.out_dir / f"refined_{Path(video_path).name}"
        out_p.write_bytes(b"REFINED_MP4_DATA")
        return SimpleNamespace(success=True, generated_files=[str(out_p)], errors=[])

    def close(self):
        pass


class TestRemoteWgpIntegration(unittest.TestCase):
    def setUp(self):
        os.environ["REMOTE_WGP_QUIET"] = "1"
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.renders_dir = self.root / "renders"
        self.anchors_dir = self.root / "anchors"
        self.jobs_dir = self.root / "jobs"
        for d in (self.renders_dir, self.anchors_dir, self.jobs_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.ctx = SimpleNamespace(
            project_dir=self.root,
            renders_dir=self.renders_dir,
            anchors_dir=self.anchors_dir,
            jobs_dir=self.jobs_dir,
        )
        self.mock_sessions: list[_MockWgpSession] = []
        self.session_mode = "ok"

        from work.remote_wgp_daemon import create_daemon_server

        def _factory(out_dir: Path):
            s = _MockWgpSession(out_dir, mode=self.session_mode)
            self.mock_sessions.append(s)
            return s

        self.httpd, self.daemon_state = create_daemon_server(
            host="127.0.0.1",
            port=0,
            token="test-secret-token",
            cache_dir=self.root / "daemon_cache",
            session_factory=_factory,
        )
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.srv_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.srv_thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.daemon_state.close()
        self.tmp.cleanup()

    def test_auth_rejection_and_health(self):
        req = urllib.request.Request(f"{self.base_url}/v1/health", headers={"X-Worker-Token": "wrong"})
        with self.assertRaises(urllib.error.HTTPError) as ctx_err:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx_err.exception.code, 401)

        from work.ui.server_remote_wgp import probe_remote_wgp_health
        h = probe_remote_wgp_health(url=self.base_url, token="test-secret-token", timeout_s=3.0)
        self.assertTrue(h["online"])
        self.assertFalse(h["busy"])

    def test_asset_upload_dedup_progress_and_cleanup(self):
        from work.pipeline.remote_wgp_bridge import RemoteWgpSession

        anchor_img = self.anchors_dir / "A01_Hero.jpg"
        anchor_img.write_bytes(b"\xff\xd8\xff" + b"A" * 2048)
        wav_file = self.root / "S01_male.wav"
        wav_file.write_bytes(b"RIFF" + b"0" * 1024)

        sess = RemoteWgpSession(self.ctx, base_url=self.base_url, token="test-secret-token")
        defs = sess.get_default_settings("minimax_h3_fl2va_pruned_pdd")
        self.assertEqual(defs["num_inference_steps"], 8)

        task = {
            "model_type": "minimax_h3_fl2va_pruned_pdd",
            "prompt": "Singer performs",
            "image_start": str(anchor_img),
            "audio_guide": str(wav_file),
            "output_filename": "S01_solo_1344x768",
            "seed": 1001,
            "image_mode": 0,
        }
        handle = sess.submit_task(task)
        steps_seen = []
        for ev in handle.events.iter_with_heartbeats(timeout=0.1):
            if ev is not None and ev.kind == "progress" and getattr(ev.data, "current_step", None):
                steps_seen.append(ev.data.current_step)
        res = handle.result()
        self.assertTrue(res.success, f"Expected success, got {res.errors}")
        self.assertEqual(steps_seen, [1, 2, 3])
        out_p = Path(res.generated_files[0])
        self.assertTrue(out_p.is_file())
        self.assertIn(b"FAKE_MEDIA_OUTPUT_1001", out_p.read_bytes())
        self.assertNotIn(res.job_id, self.daemon_state.jobs)

        cached_sha = next(self.daemon_state.assets_dir.glob("*")).stem
        self.assertTrue(sess._head_asset(cached_sha))
        sess.close()

    def test_mid_flight_cancel(self):
        from work.pipeline.remote_wgp_bridge import RemoteWgpSession

        self.session_mode = "slow"
        sess = RemoteWgpSession(self.ctx, base_url=self.base_url, token="test-secret-token")
        handle = sess.submit_task({
            "model_type": "minimax_h3_fl2va_pruned_pdd",
            "prompt": "Slow render",
            "output_filename": "S02_solo",
            "seed": 7,
        })
        for ev in handle.events.iter_with_heartbeats(timeout=0.1):
            if ev is not None and ev.kind == "progress" and getattr(ev.data, "current_step", None) == 1:
                handle.cancel()
                break
        res = handle.result()
        self.assertFalse(res.success)
        self.assertTrue(any("cancel" in e.message.lower() for e in res.errors))
        sess.close()

    def test_postprocessing_proxy(self):
        from work.pipeline.remote_wgp_bridge import RemoteWgpSession

        self.session_mode = "slow"
        clip = self.renders_dir / "S03_solo.mp4"
        clip.write_bytes(b"RAW_CLIP_BYTES")
        sess = RemoteWgpSession(self.ctx, base_url=self.base_url, token="test-secret-token")
        seen_busy: list[bool] = []
        result_box: list = []

        def _go():
            result_box.append(sess.run_media_postprocessing(str(clip), spatial_upsampling="flashvsrplus*2"))

        t = threading.Thread(target=_go, daemon=True)
        t.start()
        deadline = time.time() + 3.0
        while t.is_alive() and time.time() < deadline:
            if self.daemon_state.health_snapshot().get("busy"):
                seen_busy.append(True)
                break
            time.sleep(0.02)
        t.join(timeout=5.0)
        res = result_box[0]
        self.assertTrue(res.success)
        self.assertTrue(seen_busy, "Async postprocess should mark /v1/health busy while running")
        self.assertEqual(Path(res.generated_files[0]).read_bytes(), b"REFINED_MP4_DATA")
        sess.close()

    def test_scheduler_anchor_gate_speed_ranking_and_dedupe(self):
        from work.ui import server_engine_io as io_mod
        from work.ui import server_remote_wgp as srw

        dummy_srv = SimpleNamespace(
            derive_scene_id=lambda fn: str(fn).split("_")[0],
            _session_completed_hashes=set(),
            _remote_wgp_excluded_stems=set(),
        )
        items = [
            {"output_filename": "A01_Hero_s1001", "stage": "anchor", "anchor_id": "A01", "status": "queued", "needs_render": True, "backend": "local", "model_type": "flux2_klein_9b"},
            {"output_filename": "S01_solo_1344x768", "scene_id": "S01", "anchor_id": "A01", "status": "queued", "needs_render": True, "backend": "local", "duration": 4.0, "model_type": "h3"},
            {"output_filename": "S02_solo_1344x768", "scene_id": "S02", "anchor_id": "A02", "status": "queued", "needs_render": True, "backend": "local", "duration": 12.0, "model_type": "h3"},
            {"output_filename": "S03_solo_1344x768", "scene_id": "S03", "anchor_id": "A02", "status": "queued", "needs_render": True, "backend": "local", "duration": 5.0, "model_type": "h3"},
        ]
        elig_local = [it["output_filename"] for _, it in io_mod._iter_eligible_items(items, "local", dummy_srv)]
        self.assertIn("A01_Hero_s1001", elig_local)
        self.assertNotIn("S01_solo_1344x768", elig_local)
        self.assertIn("S02_solo_1344x768", elig_local)

        srw.note_remote_loaded_model("")
        _, pick1 = io_mod.pick_next_eligible_item(items, "remote_wgp", dummy_srv)
        self.assertEqual(pick1["output_filename"], "A01_Hero_s1001")

        items[0]["status"] = "rendering"
        items[0]["active_backend"] = "local"
        _, pick2 = io_mod.pick_next_eligible_item(items, "remote_wgp", dummy_srv)
        self.assertEqual(pick2["output_filename"], "S03_solo_1344x768")

        items[3]["status"] = "rendering"
        items[3]["active_backend"] = "remote_wgp"
        io_mod.dedupe_rendering_queue_items(items, keep_stem="S03_solo_1344x768")
        self.assertEqual(items[0]["status"], "rendering")
        self.assertEqual(items[3]["status"], "rendering")

    def test_oom_failover_requeues_for_local_without_pausing_remote(self):
        from work.ui import server_remote_wgp as srw

        q_file = self.jobs_dir / "v3_queue.json"
        items = [{"output_filename": "S05_heavy", "status": "failed", "needs_render": True, "backend": "local", "reason": "CUDA OOM"}]
        q_file.write_text(json.dumps(items), encoding="utf-8")
        logs: list[str] = []
        srv = SimpleNamespace(
            queue_file_lock=threading.RLock(),
            render_lock=threading.RLock(),
            broadcast_log=logs.append,
            _remote_wgp_excluded_stems=set(),
            _session_failed_engines=set(),
        )
        ok, should_pause = srw.maybe_failover_remote_wgp_item(
            srv, self.root, q_file, "S05_heavy", items[0], 1, "CUDA OOM", "CUDA out of memory"
        )
        self.assertTrue(ok)
        self.assertFalse(should_pause)
        self.assertIn("S05_heavy", srv._remote_wgp_excluded_stems)
        updated = json.loads(q_file.read_text(encoding="utf-8"))
        self.assertEqual(updated[0]["status"], "queued")
        self.assertIn("FALLBACK TO LOCAL", updated[0]["reason"])

    def test_remote_limits_retry_and_oom_allocation_marker(self):
        from work.ui import server_engine_io as io_mod
        from work.ui import server_remote_wgp as srw

        # max_frames must enforce duration * fps fallback when video_length is absent, and allow_chained_refiners=False must filter
        cfg = {**srw.DEFAULT_REMOTE_WGP_CFG, "max_frames": 120, "allow_chained_refiners": False}
        long_dur_item = {"output_filename": "S10_solo", "status": "queued", "needs_render": True, "backend": "local", "duration": 8.0}
        chained_item = {"output_filename": "S11_solo", "status": "queued", "needs_render": True, "backend": "local", "duration": 3.0, "chained_ai_refiners": ["h3facerefine"]}
        ok_item = {"output_filename": "S12_solo", "status": "queued", "needs_render": True, "backend": "local", "duration": 3.0}
        self.assertFalse(srw.is_item_eligible_for_remote_wgp(long_dur_item, "local", cfg=cfg))
        self.assertFalse(srw.is_item_eligible_for_remote_wgp(chained_item, "local", cfg=cfg))
        self.assertTrue(srw.is_item_eligible_for_remote_wgp(ok_item, "local", cfg=cfg))

        # PyTorch 'Allocation on device' OOM triggers failover, and reset_session_blocks_for_items clears excluded stems on retry
        q_file = self.jobs_dir / "v3_queue.json"
        items = [
            {"output_filename": "S06_heavy", "status": "failed", "needs_render": True, "backend": "local", "reason": "FAIL"},
            {"output_filename": "S07_ok", "status": "failed", "needs_render": True, "backend": "local", "reason": "RETRY"},
        ]
        q_file.write_text(json.dumps(items), encoding="utf-8")
        srv = SimpleNamespace(
            PROJECTS_DIR=self.root.parent,
            queue_file_lock=threading.RLock(),
            render_lock=threading.RLock(),
            broadcast_log=lambda _m: None,
            _remote_wgp_excluded_stems=set(),
            _session_failed_engines=set(),
            _session_completed_hashes=set(),
        )
        ok, paused = srw.maybe_failover_remote_wgp_item(
            srv, self.root, q_file, "S06_heavy", items[0], 1, "FAILED", "Allocation on device failed",
        )
        self.assertTrue(ok)
        self.assertFalse(paused)
        self.assertIn("S06_heavy", srv._remote_wgp_excluded_stems)
        io_mod.reset_session_blocks_for_items(srv, [items[0]], clear_failed=True)
        self.assertNotIn("S06_heavy", srv._remote_wgp_excluded_stems)

        # Remote-only retry (local unchecked, remote_wgp checked) still requeues failed Auto (Local) items
        fake_proj = self.root.name
        wjobs = self.root / "work" / "jobs"
        wjobs.mkdir(parents=True, exist_ok=True)
        (wjobs / "v3_queue.json").write_text(json.dumps([
            {"output_filename": "S07_ok", "status": "failed", "needs_render": True, "backend": "local", "reason": "ERR"},
        ]), encoding="utf-8")
        srv.PROJECTS_DIR = self.root.parent
        orig_get_cfg = srw.get_remote_wgp_config
        srw.get_remote_wgp_config = lambda *_a, **_kw: dict(srw.DEFAULT_REMOTE_WGP_CFG)
        try:
            retried = io_mod.requeue_failed_items(srv, fake_proj, {"local": False, "remote_wgp": True, "fal": False, "minimax": False})
        finally:
            srw.get_remote_wgp_config = orig_get_cfg
        self.assertEqual(retried[0]["status"], "queued")
        self.assertEqual(retried[0]["reason"], "RETRY")

    def test_bundle_zip_and_authenticated_self_update(self):
        from work import remote_wgp_daemon as rwd
        from work.ui import server_remote_wgp as srw

        # 1. Standalone PC 2 zip pack contains minimal worker files + wrappers only (no UI/projects/tests)
        zbytes, included = srw.build_remote_wgp_bundle_bytes(include_token=False)
        self.assertGreater(len(zbytes), 1000)
        with zipfile.ZipFile(io.BytesIO(zbytes), "r") as zf:
            names = set(zf.namelist())
        self.assertIn("AIMusicVideoStudio_PC2_Worker/work/remote_wgp_daemon.py", names)
        self.assertIn("AIMusicVideoStudio_PC2_Worker/work/remote_wgp_helpers.py", names)
        self.assertIn("AIMusicVideoStudio_PC2_Worker/setup_remote_wgp.bat", names)
        self.assertIn("AIMusicVideoStudio_PC2_Worker/start_remote_wgp.bat", names)
        self.assertIn("AIMusicVideoStudio_PC2_Worker/scripts/start_remote_wgp_daemon.bat", names)
        self.assertFalse(any("/projects/" in n or "/tests/" in n or "/work/ui/" in n for n in names))
        self.assertTrue(included)

        # Verify StudioRequestHandler HTTP GET /api/remote_wgp/bundle.zip route serves the zip cleanly
        from work.ui.server_routes import StudioRequestHandler
        req_wfile = io.BytesIO()
        hdrs_sent: list[tuple[str, str]] = []
        status_sent: list[int] = []
        fake_h = SimpleNamespace(
            path="/api/remote_wgp/bundle.zip?include_token=0",
            send_response=lambda code: status_sent.append(int(code)),
            send_header=lambda k, v: hdrs_sent.append((str(k), str(v))),
            end_headers=lambda: None,
            wfile=req_wfile,
            send_json=lambda *_a, **_kw: None,
            send_error_json=lambda *_a, **_kw: None,
        )
        StudioRequestHandler.do_GET(fake_h)
        self.assertEqual(status_sent, [200])
        self.assertIn(("Content-Type", "application/zip"), hdrs_sent)
        with zipfile.ZipFile(io.BytesIO(req_wfile.getvalue()), "r") as zf_http:
            self.assertIn("AIMusicVideoStudio_PC2_Worker/work/remote_wgp_daemon.py", zf_http.namelist())

        # 2. Health reports SHA-256 & supports_self_update; open daemon (token="") refuses /v1/update with 403
        snap = self.daemon_state.health_snapshot()
        self.assertEqual(snap["daemon_sha256"], srw.get_local_daemon_sha256())
        self.assertTrue(snap["supports_self_update"])

        open_srv, open_state = rwd.create_daemon_server(host="127.0.0.1", port=0, token="", cache_dir=self.root / "open_cache")
        open_thread = threading.Thread(target=open_srv.serve_forever, daemon=True)
        open_thread.start()
        try:
            self.assertFalse(open_state.health_snapshot()["supports_self_update"])
            req_open = urllib.request.Request(
                f"http://127.0.0.1:{open_srv.server_address[1]}/v1/update",
                data=json.dumps({"files": [], "restart": False}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx_403:
                urllib.request.urlopen(req_open, timeout=5)
            self.assertEqual(ctx_403.exception.code, 403)
        finally:
            open_srv.shutdown()
            open_srv.server_close()

        # 3. Authenticated /v1/update validates traversal, checksum, syntax, GPU busy lock, then succeeds cleanly into temp dir
        def _post_update(body_obj: dict):
            req = urllib.request.Request(
                f"{self.base_url}/v1/update",
                data=json.dumps(body_obj).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Worker-Token": "test-secret-token"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))

        with self.assertRaises(urllib.error.HTTPError) as ctx_bad_path:
            _post_update({"files": [{"path": "../evil.py", "content_b64": "eA==", "sha256": hashlib.sha256(b"x").hexdigest()}], "restart": False})
        self.assertEqual(ctx_bad_path.exception.code, 400)

        with self.assertRaises(urllib.error.HTTPError) as ctx_bad_sha:
            _post_update({"files": [{"path": "work/remote_wgp_helpers.py", "content_b64": "eA==", "sha256": "0" * 64}], "restart": False})
        self.assertEqual(ctx_bad_sha.exception.code, 400)

        bad_py = b"def broken(:\n"
        with self.assertRaises(urllib.error.HTTPError) as ctx_bad_syntax:
            _post_update({"files": [{"path": "work/remote_wgp_helpers.py", "content_b64": base64.b64encode(bad_py).decode("ascii"), "sha256": hashlib.sha256(bad_py).hexdigest()}], "restart": False})
        self.assertEqual(ctx_bad_syntax.exception.code, 400)

        self.daemon_state.active_job_id = "busy_test"
        try:
            with self.assertRaises(urllib.error.HTTPError) as ctx_busy:
                _post_update({"files": [], "restart": False})
            self.assertEqual(ctx_busy.exception.code, 409)
        finally:
            self.daemon_state.active_job_id = None

        pc2_dir = self.root / "pc2_mock"
        (pc2_dir / "work").mkdir(parents=True, exist_ok=True)
        fake_daemon = pc2_dir / "work" / "remote_wgp_daemon.py"
        with mock.patch.object(rwd, "_WORKER_ROOT", pc2_dir), mock.patch.object(rwd, "_DAEMON_FILE", fake_daemon):
            new_src = b"X_UPDATED = 1\n"
            st, out = _post_update({
                "files": [{
                    "path": "work/remote_wgp_daemon.py",
                    "content_b64": base64.b64encode(new_src).decode("ascii"),
                    "sha256": hashlib.sha256(new_src).hexdigest(),
                }],
                "restart": False,
            })
            self.assertEqual(st, 200)
            self.assertTrue(out["ok"])
            self.assertEqual(fake_daemon.read_bytes(), new_src)
            self.assertFalse(out["restarting"])

            # Verify HTTP /api/remote_wgp/bundle.zip & push_remote_wgp_update helper also round-trip cleanly
            res_push = srw.push_remote_wgp_update(url=self.base_url, token="test-secret-token")
            self.assertTrue(res_push["success"])
            self.assertEqual(res_push["daemon_sha256"], srw.get_local_daemon_sha256())
            self.assertTrue((pc2_dir / "setup_remote_wgp.bat").is_file())
            self.assertTrue((pc2_dir / "start_remote_wgp.bat").is_file())
            self.assertTrue((pc2_dir / "work" / "remote_wgp_helpers.py").is_file())

        # Standalone script execution smoke check inside the isolated PC 2 directory (zero repo dependencies)
        env_path = pc2_dir / "remote_wgp_worker.env"
        env_path.write_text("REMOTE_WGP_PORT=7899\nREMOTE_WGP_TOKEN=tok_standalone\n", encoding="utf-8")
        from work import remote_wgp_helpers as rwh
        orig_port = os.environ.pop("REMOTE_WGP_PORT", None)
        orig_tok = os.environ.pop("REMOTE_WGP_TOKEN", None)
        try:
            rwh.load_worker_env_file(env_path)
            self.assertEqual(os.environ.get("REMOTE_WGP_PORT"), "7899")
            self.assertEqual(os.environ.get("REMOTE_WGP_TOKEN"), "tok_standalone")
        finally:
            os.environ.pop("REMOTE_WGP_PORT", None)
            os.environ.pop("REMOTE_WGP_TOKEN", None)
            if orig_port is not None: os.environ["REMOTE_WGP_PORT"] = orig_port
            if orig_tok is not None: os.environ["REMOTE_WGP_TOKEN"] = orig_tok

        # Direct folder export (bypassing browser AV zip scan) & clean setup.bat without RunAs/PowerShell
        exp_parent = self.root / "user_downloads"
        exp_parent.mkdir(parents=True, exist_ok=True)
        (exp_parent / "other_file.txt").write_text("keep", encoding="utf-8")
        res_exp = srw.export_remote_wgp_folder(exp_parent, include_token=True, token_override="tok_export_1", url_override="http://192.168.1.50:7870")
        self.assertTrue(res_exp["success"])
        exp_dir = Path(res_exp["path"])
        self.assertEqual(exp_dir.name, "AIMusicVideoStudio_PC2_Worker")
        self.assertTrue((exp_dir / "work" / "remote_wgp_daemon.py").is_file())
        self.assertTrue((exp_dir / "remote_wgp_worker.env").is_file())
        env_txt = (exp_dir / "remote_wgp_worker.env").read_text(encoding="utf-8")
        self.assertIn("REMOTE_WGP_PORT=7870", env_txt)
        self.assertIn("REMOTE_WGP_TOKEN=tok_export_1", env_txt)
        setup_bat = (exp_dir / "scripts" / "setup_remote_wgp.bat").read_text(encoding="utf-8").lower()
        self.assertNotIn("runas", setup_bat)
        self.assertNotIn("powershell", setup_bat)

        # Pure-Python setup wizard creates remote_wgp_worker.env with generated/provided token
        wiz_answers = iter([str(self.root / "wgp_app"), sys.executable, "7869", "wiz_secret_99"])
        wiz_env = rwh.run_setup_wizard(exp_dir, exp_dir / "work" / "remote_wgp_daemon.py", input_fn=lambda _p: next(wiz_answers))
        self.assertTrue(wiz_env.is_file())
        self.assertIn("REMOTE_WGP_PORT=7869", wiz_env.read_text(encoding="utf-8"))
        self.assertIn("REMOTE_WGP_TOKEN=wiz_secret_99", wiz_env.read_text(encoding="utf-8"))

    def test_active_job_health_cancel_and_409_busy_protection(self):
        from work.pipeline.remote_wgp_bridge import RemoteWgpSession
        from work.ui import server_remote_wgp as srw

        class _BlockingHandle:
            def __init__(self, out_dir: Path, task_cfg: dict):
                self.events = _MockEvents([
                    SimpleNamespace(kind="progress", data=SimpleNamespace(
                        phase="Denoising", raw_phase="Denoising 4/8", status="Step 4/8",
                        current_step=4, total_steps=8, window_index=1, window_count=2, progress=50.0,
                    ))
                ])
                self._cancel = threading.Event()
                self._done = threading.Event()
                self._res = None

                def _run():
                    try:
                        deadline = time.time() + 5.0
                        while not self._cancel.is_set() and time.time() < deadline:
                            time.sleep(0.02)
                        self._res = SimpleNamespace(
                            success=False, generated_files=[],
                            errors=[SimpleNamespace(message="Cancelled" if self._cancel.is_set() else "Timeout")],
                        )
                    finally:
                        self._done.set()
                        self.events.close()

                threading.Thread(target=_run, daemon=True).start()

            def cancel(self):
                self._cancel.set()

            def result(self):
                self._done.wait(timeout=6.0)
                return self._res

        orig_factory = self.daemon_state._session_factory
        self.daemon_state.close()
        self.daemon_state._session_factory = lambda out_d: SimpleNamespace(
            get_default_settings=lambda mt: {"model_type": mt, "custom_settings": {}},
            submit_task=lambda cfg: _BlockingHandle(self.root, cfg),
            close=lambda: None,
        )

        # 1. Start active job on daemon and wait briefly for progress telemetry
        sub = self.daemon_state.submit_job("job_busy_s35", {
            "model_type": "wan22_ti2v_5b",
            "output_filename": "S35_silent_1280x720",
        })
        self.assertEqual(sub["status"], "running")
        for _ in range(30):
            h_now = srw.probe_remote_wgp_health(url=self.base_url, token="test-secret-token", timeout_s=3.0)
            if h_now.get("busy") and isinstance(h_now.get("active_job"), dict) and h_now["active_job"].get("step") == 4:
                break
            time.sleep(0.03)
        self.assertTrue(h_now["online"])
        self.assertTrue(h_now["busy"])
        self.assertEqual(h_now["active_job_id"], "job_busy_s35")
        aj = h_now["active_job"]
        self.assertEqual(aj["output_filename"], "S35_silent_1280x720")
        self.assertEqual(aj["filename"], "S35_silent_1280x720.mp4")
        self.assertEqual(aj["model_type"], "wan22_ti2v_5b")
        self.assertEqual(aj["pct"], 50.0)
        self.assertEqual(aj["step"], 4)
        self.assertEqual(aj["total_steps"], 8)

        # 2. pre_claim_remote_wgp_check detects busy PC 2 and pauses remote slot cleanly
        qfile = self.jobs_dir / "v3_queue.json"
        qfile.write_text(json.dumps([{"output_filename": "S35_silent_1280x720", "status": "rendering", "backend": "local"}]), encoding="utf-8")
        logs: list[str] = []
        woken: list[str] = []
        dummy_srv = SimpleNamespace(
            dummy_render_mode=False,
            render_lock=threading.RLock(),
            queue_file_lock=threading.RLock(),
            _session_failed_engines=set(),
            queue_worker_active=True,
            enabled_engines={"local": True, "remote_wgp": True},
            render_status={"current_project": "proj_demo"},
            broadcast_log=logs.append,
            wake_enabled_engine_workers=lambda _s, sl: woken.append(sl),
        )
        orig_cfg_fn = srw.get_remote_wgp_config
        srw.get_remote_wgp_config = lambda *_a, **_kw: {**srw.DEFAULT_REMOTE_WGP_CFG, "url": self.base_url, "token": "test-secret-token"}
        try:
            ok_claim = srw.pre_claim_remote_wgp_check(dummy_srv)
            self.assertFalse(ok_claim)
            self.assertIn("remote_wgp", dummy_srv._session_failed_engines)
            self.assertTrue(any("PC 2 is busy" in m for m in logs))

            # 3. Direct 409 busy error on failover re-queues task instead of failing
            fo_ok, fo_pause = srw.maybe_failover_remote_wgp_item(
                dummy_srv, self.root, qfile, "S35_silent_1280x720",
                {"output_filename": "S35_silent_1280x720"}, 1,
                "RUNTIME", 'Remote GPU HTTP 409 on /v1/jobs: {"error": "Remote GPU is already busy running another job"}',
            )
            self.assertTrue(fo_ok)
            self.assertTrue(fo_pause)
            q_after = json.loads(qfile.read_text(encoding="utf-8"))
            self.assertEqual(q_after[0]["status"], "queued")
            self.assertEqual(q_after[0]["reason"], "FALLBACK TO LOCAL (REMOTE BUSY)")

            # 4. cancel_remote_and_wake cancels PC 2 active job via /v1/jobs/cancel_active and wakes queue
            cres = srw.cancel_remote_and_wake(dummy_srv, url=self.base_url, token="test-secret-token")
            self.assertTrue(cres["ok"])
            self.assertEqual(cres.get("cancelled_job_id"), "job_busy_s35")
            self.assertNotIn("remote_wgp", dummy_srv._session_failed_engines)
            self.assertIn("proj_demo", woken)
            for _ in range(30):
                h_idle = srw.probe_remote_wgp_health(url=self.base_url, token="test-secret-token", timeout_s=3.0)
                if not h_idle.get("busy"):
                    break
                time.sleep(0.03)
            self.assertFalse(h_idle["busy"])
            self.assertIsNone(h_idle["active_job"])
        finally:
            srw.get_remote_wgp_config = orig_cfg_fn

        # 5. Rapid back-to-back sequential RemoteWgpSession runs must never race into HTTP 409
        self.daemon_state.close()
        self.daemon_state._session_factory = orig_factory
        sess1 = RemoteWgpSession(self.ctx, base_url=self.base_url, token="test-secret-token")
        h1 = sess1.submit_task({"model_type": "wan22", "output_filename": "seq_a", "seed": 1})
        res1 = h1.result()
        self.assertTrue(res1.success, msg=f"First job failed: {res1.errors}")
        sess2 = RemoteWgpSession(self.ctx, base_url=self.base_url, token="test-secret-token")
        h2 = sess2.submit_task({"model_type": "wan22", "output_filename": "seq_b", "seed": 2})
        res2 = h2.result()
        self.assertTrue(res2.success, msg=f"Back-to-back second job failed (409 race?): {res2.errors}")

    def test_frontend_remote_wgp_tracking_and_refresh_resilience(self):
        import subprocess
        node_script = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const els = {};
const mkEl = (id) => {
  if (!els[id]) els[id] = {
    id, innerHTML: "", textContent: "", value: "", style: {}, checked: false, disabled: false,
    dataset: {}, listeners: {},
    classList: { toggle() {}, add() {}, remove() {} },
    addEventListener(ev, fn) { this.listeners[ev] = fn; },
    appendChild() {}, prepend() {}, insertAdjacentElement() {},
    querySelector(sel) { return sel.includes("remote_wgp") ? els._chkRemote || null : null; },
    querySelectorAll() { return []; },
    closest() { return null; },
  };
  return els[id];
};
els._chkRemote = { dataset: { engine: "remote_wgp" }, checked: false, addEventListener() {} };
const bar = mkEl("consoleEngineToggles");
bar.querySelector = (s) => (s.includes("remote_wgp") && els._injected) ? els._chkRemote : (s.includes("local") ? { closest: () => ({ insertAdjacentElement: () => { els._injected = true; } }) } : null);
const tab = mkEl("tab-settings");
tab.appendChild = (node) => { els._settingsCard = node; };

let pollUrlSeen = [];
const ctx = {
  console, Math, Date, JSON, Map, Set, Array, Object, Number, String, Boolean, URLSearchParams,
  location: { search: "" },
  EventSource: function () { this.close = () => {}; },
  setTimeout, clearTimeout, setInterval: () => 99, clearInterval: () => {},
  document: {
    activeElement: null, hidden: false,
    getElementById: (id) => mkEl(id),
    createElement: (tag) => mkEl("_tmp_" + tag + Math.random()),
    querySelector: () => null,
    querySelectorAll: () => [],
  },
  fetch: async (url) => {
    pollUrlSeen.push(url);
    if (String(url).startsWith("/api/remote_wgp/config")) {
      return { ok: true, json: async () => ({ success: true, config: { label: "RTX 3070", url: "http://pc2:7865" }, health: { online: true, busy: false } }) };
    }
    if (String(url).startsWith("/api/remote_wgp/test")) {
      return { ok: true, json: async () => ({ success: true, health: { online: true, busy: true, gpu_name: "RTX 3070", vram_gb: 8 } }) };
    }
    if (String(url).startsWith("/api/render/status")) {
      return { ok: true, json: async () => ({
        running: false, queue_worker_active: false,
        enabled_engines: { local: true, remote_wgp: true, fal: false, minimax: false },
        max_parallel: { local: 1, remote_wgp: 1, fal: 1, minimax: 1 },
        engines: {
          local: { running: false, active_tasks: [] },
          remote_wgp: {
            running: false, active_tasks: [],
            remote_health: {
              online: true, busy: true, active_job_id: "job_ext_35", gpu_name: "RTX 3070", vram_gb: 8,
              active_job: { job_id: "job_ext_35", filename: "S35_silent.mp4", model_type: "wan22", phase: "Sampling", pct: 42, step: 3, total_steps: 7, started_at: 1000 },
            },
          },
          fal: { running: false, active_tasks: [] },
          minimax: { running: false, active_tasks: [] },
        },
      }) };
    }
    return { ok: true, json: async () => ({ success: true, queue: [] }) };
  },
  state: {
    currentSlug: "not_there_yet_v3",
    renderQueue: [{ idx: 1, filename: "S35_silent.mp4", output_filename: "S35_silent", status: "rendering", backend: "local", active_backend: "remote_wgp" }],
    sseTaskStatuses: new Map(), activeJobs: new Map(), sseRawLogs: [], renderStartTime: null, renderTimerInterval: null, isEngineRunning: false,
  },
  escapeHtml: (s) => String(s),
  showToast: () => {},
  renderQueueUI: () => {},
  refreshProjectAssets: () => {},
  resetEngineUI: () => {},
  updateActiveProgressBarDOM: () => {},
  setConsoleView: () => {},
  saveProjectData: async () => {},
};
ctx.window = ctx; ctx.global = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync("work/ui/static/js/queue_engines.js", "utf8"), ctx);
vm.runInContext(fs.readFileSync("work/ui/static/js/queue_and_console.js", "utf8"), ctx);
vm.runInContext(fs.readFileSync("work/ui/static/js/remote_wgp_settings.js", "utf8"), ctx);

(async () => {
  // 0. Wait for startup _loadConfig -> _testConnection(true) probe to see busy=true when renderStatus was initially idle
  await new Promise((r) => setTimeout(r, 30));
  assert.ok(ctx.state.renderTimerInterval, "Startup /api/remote_wgp/test busy=true must start poll interval immediately");
  assert.ok(ctx.state.activeJobs.has("remote_wgp:ext:job_ext_35"), "Startup probe busy=true must render external PC 2 lane immediately");

  // 0b. reconcileQueueStatuses keeps queue row rendering for external unattached PC 2 busy job
  const extQ = [{ idx: 1, filename: "S35_silent.mp4", output_filename: "S35_silent", status: "queued", backend: "local", needs_render: true }];
  ctx.reconcileQueueStatuses(extQ, {
    running: false, queue_worker_active: false, current_project: "not_there_yet_v3",
    engines: {
      local: { running: false, active_tasks: [] },
      remote_wgp: { running: false, active_tasks: [], remote_health: { online: true, busy: true, active_job: { filename: "S35_silent.mp4", pct: 42, step: 3, total_steps: 7 } } },
    },
  }, null, false);
  assert.strictEqual(extQ[0].status, "rendering");
  assert.strictEqual(extQ[0].pct, 42);

  // 0c. syncRemoteWgpFromStatus enriches attached starting slot from remote_health.active_job without duplicating lane
  const mergedJobs = new Map([["remote_wgp:S35_silent.mp4", { key: "remote_wgp:S35_silent.mp4", backend: "remote_wgp", stem: "S35_silent", filename: "S35_silent.mp4", running: true, phase: "starting", raw_phase: "Initializing engine...", pct: 0, step: null }]]);
  const mergedSeen = new Set(["remote_wgp:S35_silent.mp4"]);
  ctx.syncRemoteWgpFromStatus({
    running: true,
    engines: {
      remote_wgp: {
        running: true,
        active_tasks: [{ filename: "S35_silent.mp4" }],
        remote_health: { online: true, busy: true, active_job_id: "job_ext_35", active_job: { job_id: "job_ext_35", filename: "S35_silent.mp4", phase: "inference", raw_phase: "Denoising", pct: 55, step: 4, total_steps: 8 } },
      },
    },
  }, mergedJobs, mergedSeen);
  assert.strictEqual(mergedJobs.size, 1, "Enriching attached remote slot must not create duplicate lane");
  assert.strictEqual(mergedJobs.get("remote_wgp:S35_silent.mp4").pct, 55);
  assert.strictEqual(mergedJobs.get("remote_wgp:S35_silent.mp4").step, 4);
  // 1. _resolveSseBackend prefers live activeJobs over queue fallback, and active_backend over local default
  assert.strictEqual(ctx._resolveSseBackend({ filename: "S35_silent.mp4" }), "remote_wgp");
  ctx.state.activeJobs.set("remote_wgp:AnchorA.jpg", { key: "remote_wgp:AnchorA.jpg", backend: "remote_wgp", filename: "AnchorA.jpg", stem: "AnchorA", running: true });
  ctx.state.renderQueue = []; // simulate F5 refresh before queue JSON has loaded
  assert.strictEqual(ctx._resolveSseBackend({ filename: "AnchorA.jpg" }), "remote_wgp");

  // 2. syncMultiEngineStatusUI renders external busy lane when PC 2 has unattached active job
  ctx.syncMultiEngineStatusUI({
    running: false, queue_worker_active: false,
    enabled_engines: { local: true, remote_wgp: true, fal: false, minimax: false },
    engines: {
      local: { running: false, active_tasks: [] },
      remote_wgp: {
        running: false, active_tasks: [],
        remote_health: {
          online: true, busy: true, active_job_id: "job_ext_35", gpu_name: "RTX 3070", vram_gb: 8,
          active_job: { job_id: "job_ext_35", filename: "S35_silent.mp4", model_type: "wan22", phase: "Sampling", pct: 42, step: 3, total_steps: 7, started_at: 1000 },
        },
      },
      fal: { running: false, active_tasks: [] }, minimax: { running: false, active_tasks: [] },
    },
  });
  assert.strictEqual(ctx.hasRemoteWgpBusy(ctx.state.renderStatus), true);
  assert.ok(ctx.state.activeJobs.has("remote_wgp:ext:job_ext_35"));
  const laneHtml = mkEl("multiEngineActiveLanes").innerHTML;
  assert.ok(laneHtml.includes("S35_silent.mp4"), "External busy lane should display filename");
  assert.ok(laneHtml.includes("42%"), "External busy lane should display live progress pct");

  // 3. loadProjectQueue on browser refresh starts polling + renders external PC 2 busy lane even when PC 1 running=false
  ctx.state.activeJobs.clear();
  ctx.state.renderTimerInterval = null;
  ctx.state.renderStartTime = null;
  pollUrlSeen.length = 0;
  await ctx.loadProjectQueue("not_there_yet_v3");
  assert.ok(ctx.state.renderTimerInterval, "loadProjectQueue must start poll interval when PC 2 remote_health.busy=true");
  assert.ok(ctx.state.activeJobs.has("remote_wgp:ext:job_ext_35"), "loadProjectQueue must restore external PC 2 busy lane");
  pollUrlSeen.length = 0;
  await ctx.updateRenderTimer(false);
  assert.ok(pollUrlSeen.includes("/api/render/status"), "updateRenderTimer must poll status while PC 2 busy");

  // 4. Subsequent idle status removes external lane cleanly
  ctx.syncMultiEngineStatusUI({
    running: false, queue_worker_active: false,
    engines: {
      local: { running: false, active_tasks: [] },
      remote_wgp: { running: false, active_tasks: [], remote_health: { online: true, busy: false, active_job: null } },
      fal: { running: false, active_tasks: [] }, minimax: { running: false, active_tasks: [] },
    },
  });
  assert.strictEqual(ctx.hasRemoteWgpBusy(ctx.state.renderStatus), false);
  assert.strictEqual(ctx.state.activeJobs.has("remote_wgp:ext:job_ext_35"), false);
  console.log("REMOTE_WGP_UI_SYNC_OK");
})().catch((e) => { console.error(e); process.exit(1); });
"""
        res = subprocess.run(["node", "-e", node_script], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, f"Node VM failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
        self.assertIn("REMOTE_WGP_UI_SYNC_OK", res.stdout)

    def test_remote_vram_oom_and_failure_never_stalls_local_queue(self):
        """Wan2GP 'unsufficient VRAM' must trigger OOM handling, pinned remote OOM skips only that scene,
        and non-OOM remote pauses never stop Local GPU queued scenes or uncheck Local."""
        from work.ui import server, server_engine_io as io_mod, server_remote_wgp as srw

        p_dir = self.root.parent / "iso_proj"
        j_dir = p_dir / "work" / "jobs"
        j_dir.mkdir(parents=True, exist_ok=True)
        cfg_p = p_dir / "iso_proj.json"
        cfg_p.write_text(json.dumps({"project": {"name": "Iso"}, "scenes": []}), encoding="utf-8")

        # 1. Verify 'unsufficient VRAM' matches both local and remote OOM detectors
        vram_err = "The generation of the video has encountered an error: it is likely that you have unsufficient VRAM and you should therefore reduce the video resolution or its number of frames."
        (j_dir / "engine_status_local__S15_silent_1920x1088.json").write_text(
            json.dumps({"state": "failed", "updated_at": time.time(), "error": [vram_err]}), encoding="utf-8",
        )
        self.assertTrue(io_mod.is_oom_failure(None, p_dir, "local", "S15_silent_1920x1088", attempt_t0=time.time() - 5.0))

        # 2. Multi-engine scheduler: remote pinned S15 fails OOM -> remote continues to S16; non-OOM S17 pauses remote ONLY -> local completes S18 & S19
        q_file = j_dir / "v3_queue.json"
        q_items = [
            {"id": "S15_silent_1920x1088.mp4", "scene_id": "S15", "target_arg": "S15", "filename": "S15_silent_1920x1088.mp4", "output_filename": "S15_silent_1920x1088", "backend": "local", "backend_override": "remote_wgp", "status": "queued", "needs_render": True, "duration": 2.0, "model_type": "m1"},
            {"id": "S16_silent_1920x1088.mp4", "scene_id": "S16", "target_arg": "S16", "filename": "S16_silent_1920x1088.mp4", "output_filename": "S16_silent_1920x1088", "backend": "local", "backend_override": "remote_wgp", "status": "queued", "needs_render": True, "duration": 2.0, "model_type": "m1"},
            {"id": "S17_silent_1920x1088.mp4", "scene_id": "S17", "target_arg": "S17", "filename": "S17_silent_1920x1088.mp4", "output_filename": "S17_silent_1920x1088", "backend": "local", "backend_override": "remote_wgp", "status": "queued", "needs_render": True, "duration": 2.0, "model_type": "m1"},
            {"id": "S18_silent_1920x1088.mp4", "scene_id": "S18", "target_arg": "S18", "filename": "S18_silent_1920x1088.mp4", "output_filename": "S18_silent_1920x1088", "backend": "local", "status": "queued", "needs_render": True, "duration": 4.0, "model_type": "m1"},
            {"id": "S19_solo_1920x1088.mp4", "scene_id": "S19", "target_arg": "S19", "filename": "S19_solo_1920x1088.mp4", "output_filename": "S19_solo_1920x1088", "backend": "local", "continue_from": "S18", "status": "queued", "needs_render": True, "duration": 4.0, "model_type": "m1"},
        ]
        q_file.write_text(json.dumps(q_items), encoding="utf-8")

        orig_pdir = server.PROJECTS_DIR
        orig_enabled = dict(getattr(server, "enabled_engines", {}))
        orig_dummy = getattr(server, "dummy_render_mode", False)
        orig_health = dict(srw._health_cache)
        ran_log: list[tuple[str, str]] = []
        lock = threading.Lock()
        s18_gate = threading.Event()
        orig_get_cfg = srw.get_remote_wgp_config
        srw.get_remote_wgp_config = lambda *_a, **_kw: {**srw.DEFAULT_REMOTE_WGP_CFG, "enabled": True, "url": "http://127.0.0.1:9", "assist_local_queue": False}

        def _fake_exec(args_list, _slug, engine_tag=None, target_filename=None, **_kw):
            sid = str(args_list[1])
            bk = str(engine_tag) if engine_tag else (
                args_list[args_list.index("--backend") + 1]
                if "--backend" in args_list and args_list.index("--backend") + 1 < len(args_list)
                else "local"
            )
            with lock:
                ran_log.append((bk, sid))
            if sid == "S15":
                (j_dir / "engine_status_remote_wgp__S15_silent_1920x1088.json").write_text(
                    json.dumps({"state": "failed", "updated_at": time.time(), "error": [vram_err]}), encoding="utf-8",
                )
                return 1
            if sid == "S16":
                return 0
            if sid == "S17":
                (j_dir / "engine_status_remote_wgp__S17_silent_1920x1088.json").write_text(
                    json.dumps({"state": "failed", "updated_at": time.time(), "error": ["Connection refused on PC 2"]}), encoding="utf-8",
                )
                return 1
            if sid == "S18":
                s18_gate.wait(timeout=3.0)
                return 0
            return 0

        try:
            server.PROJECTS_DIR = self.root.parent
            server.dummy_render_mode = True
            server.render_status["current_project"] = None
            with mock.patch.object(server, "execute_single_render", side_effect=_fake_exec), \
                 mock.patch.object(srw, "pre_claim_remote_wgp_check", return_value=True), \
                 mock.patch.object(server, "run_stitch_worker", return_value=True):
                server.run_queue_worker("iso_proj", force_restart=False, enabled_engines={"local": True, "remote_wgp": True, "fal": False, "minimax": False})
                dl = time.time() + 4.0
                while ("remote_wgp", "S17") not in ran_log and time.time() < dl:
                    time.sleep(0.02)
                self.assertIn(("remote_wgp", "S16"), ran_log, "Pinned S15 OOM must NOT stop Remote GPU from continuing to S16")
                s18_gate.set()
                dl2 = time.time() + 5.0
                while server.queue_worker_active and time.time() < dl2:
                    time.sleep(0.03)
            self.assertFalse(server.queue_worker_active)
            self.assertIn(("local", "S18"), ran_log)
            self.assertIn(("local", "S19"), ran_log, "Remote GPU non-OOM failure must NOT stop Local GPU from running S18 & S19")
            self.assertTrue(server.enabled_engines["local"], "Local checkbox preference must stay True")
            q_after = {x["scene_id"]: x["status"] for x in json.loads(q_file.read_text(encoding="utf-8"))}
            self.assertEqual(q_after["S15"], "failed")
            self.assertEqual(q_after["S16"], "completed")
            self.assertEqual(q_after["S17"], "failed")
            self.assertEqual(q_after["S18"], "completed")
            self.assertEqual(q_after["S19"], "completed")

            # 3. Stopping local engine without filename during multi-engine run pauses session without unchecking enabled_engines['local']
            server.engine_workers["remote_wgp"]["running"] = True
            server.engine_workers["local"]["running"] = True
            server.queue_worker_active = True
            server.kill_active_render(target_slug="iso_proj", backend="local")
            self.assertTrue(server.enabled_engines["local"], "Stopping local mid-run must pause session via _session_failed_engines, not uncheck Local")
            self.assertIn("local", getattr(server, "_session_failed_engines", set()))
            # 4. Unrelated kill_active_render (no remote slot & different project) must NEVER cancel PC 2 even if cached health is busy
            srw._health_cache.update({"online": True, "busy": True, "active_job_id": "j_real_pc2"})
            server.render_status["current_project"] = "real_proj"
            server.enabled_engines["remote_wgp"] = False
            with mock.patch.object(srw, "cancel_remote_active_job") as cancel_spy:
                server.kill_active_render(target_slug="unrelated_e2e_proj")
                cancel_spy.assert_not_called()

            # 5. Cold get_status_remote_health (checked_at == 0.0) probes inline so first /api/render/status sees busy=True immediately
            srw._health_cache.update({"checked_at": 0.0, "busy": False, "online": False})
            with mock.patch.object(srw, "probe_remote_wgp_health", return_value={"online": True, "busy": True, "checked_at": time.time()}) as probe_spy:
                cold_h = srw.get_status_remote_health(refresh_async=True)
                self.assertTrue(cold_h["busy"])
                probe_spy.assert_called_once()
        finally:
            srw._health_cache.clear()
            srw._health_cache.update(orig_health)
            server.kill_active_render(target_slug="iso_proj")
            srw.get_remote_wgp_config = orig_get_cfg
            server.PROJECTS_DIR = orig_pdir
            server.dummy_render_mode = orig_dummy
            server.enabled_engines.update(orig_enabled)
            server._session_failed_engines = set()
            for b in ("local", "remote_wgp", "fal", "minimax"):
                server.engine_workers[b].update({"running": False, "draining": False, "active_process": None, "filename": None, "stop_requested": False})

    def test_timeout_default_nonblocking_health_poll_recovery_and_auto_wake(self):
        import subprocess
        from work import remote_wgp_helpers as rwh
        from work.pipeline.remote_wgp_bridge import RemoteWgpSession, resolve_remote_wgp_settings
        from work.ui import server, server_remote_wgp as srw

        # 1. Remote WGP default timeout matches local_wgp (7200s) when unset
        self.assertEqual(srw.DEFAULT_REMOTE_WGP_CFG["timeout_s"], 7200)
        empty_cfg_dir = self.root / "clean_cfg"
        empty_cfg_dir.mkdir(parents=True, exist_ok=True)
        (empty_cfg_dir / "local_config.json").write_text("{}", encoding="utf-8")
        orig_env_to = os.environ.pop("REMOTE_WGP_TIMEOUT_S", None)
        try:
            self.assertEqual(resolve_remote_wgp_settings(empty_cfg_dir)["timeout_s"], 7200.0)
        finally:
            if orig_env_to is not None:
                os.environ["REMOTE_WGP_TIMEOUT_S"] = orig_env_to

        # 2. collect_available_model_names caches models and never stalls /v1/health on a wedged session
        call_cnt = [0]
        slow_gate = threading.Event()

        class _SlowSess:
            def list_model_availability(self):
                call_cnt[0] += 1
                if call_cnt[0] >= 2:
                    slow_gate.wait(timeout=4.0)
                return {"m_fast": {"available": True, "model_type": "m_fast"}}

        s_obj = _SlowSess()
        self.assertEqual(rwh.collect_available_model_names(s_obj), ["m_fast"])
        t_start = time.time()
        self.assertEqual(rwh.collect_available_model_names(s_obj), ["m_fast"])
        self.assertLess(time.time() - t_start, 0.5, "Cached model availability must return immediately")
        slow_gate.set()

        # 3. _poll_remote_job recovers seamlessly if /v1/jobs/<id> blips while /v1/health shows job active
        sess = RemoteWgpSession(self.ctx, base_url=self.base_url, token="test-secret-token")
        sess._POLL_MAX_ERRORS = 2
        sess._POLL_BACKOFF_CAP_S = 0.05
        orig_req = sess._req_json
        poll_calls = [0]

        def _flaky_req(path, method="GET", payload=None, timeout=30.0):
            if path.startswith("/v1/jobs/") and "?" in path:
                poll_calls[0] += 1
                if poll_calls[0] <= 2:
                    raise ConnectionError("Transient LAN blip")
                return {
                    "job_id": "j_rec_1", "status": "completed", "output_count": 1, "errors": [],
                    "events": [{"seq": 1, "kind": "progress", "data": {"phase": "done", "progress": 100}}],
                }
            if path == "/v1/health":
                return {"ok": True, "busy": True, "active_job_id": "j_rec_1", "active_job": {"job_id": "j_rec_1", "phase": "inference"}}
            return orig_req(path, method=method, payload=payload, timeout=timeout)

        out_clip = self.renders_dir / "rec_test.mp4"
        out_clip.write_bytes(b"OK_CLIP")
        sess._req_json = _flaky_req
        sess._collect_local_or_download = lambda *_a, **_kw: out_clip
        sess._cleanup_remote_job = lambda _jid: None
        res_ok = sess._poll_remote_job("j_rec_1", self.renders_dir, "rec_test")
        self.assertTrue(res_ok.success)
        self.assertGreaterEqual(poll_calls[0], 3)

        # If daemon stays busy while /v1/jobs poll exhausts retries, error explicitly reports PC 2 still busy
        def _dead_poll_busy_health(path, method="GET", payload=None, timeout=30.0):
            if path == "/v1/health":
                return {"ok": True, "busy": True, "active_job_id": "other_or_draining"}
            if path.endswith("/cancel"):
                return {"cancelled": True}
            raise ConnectionError("Read timeout on /v1/jobs")

        sess._req_json = _dead_poll_busy_health
        with self.assertRaises(RuntimeError) as ctx_busy_err:
            sess._poll_remote_job("j_stuck", self.renders_dir, "stuck")
        self.assertIn("still cancelling/busy", str(ctx_busy_err.exception))

        # 4. cancel_job exposes cancelling telemetry immediately while Wan2GP drains step
        drain_gate = threading.Event()

        class _SlowCancelHandle:
            def __init__(self):
                self.events = _MockEvents([])
                self._res = None
                self._done = threading.Event()
                def _run():
                    drain_gate.wait(timeout=3.0)
                    self._res = SimpleNamespace(success=False, generated_files=[], errors=[SimpleNamespace(message="Cancelled")])
                    self._done.set()
                    self.events.close()
                threading.Thread(target=_run, daemon=True).start()
            def cancel(self):
                pass
            def result(self):
                self._done.wait(timeout=3.5)
                return self._res

        orig_factory = self.daemon_state._session_factory
        self.daemon_state.close()
        self.daemon_state._session_factory = lambda _d: SimpleNamespace(
            get_default_settings=lambda mt: {"model_type": mt},
            submit_task=lambda _cfg: _SlowCancelHandle(),
            close=lambda: None,
        )
        try:
            self.daemon_state.submit_job("j_drain_1", {"model_type": "wan22", "output_filename": "S07_drain"})
            time.sleep(0.05)
            self.assertTrue(self.daemon_state.cancel_job("j_drain_1"))
            h_canc = srw.probe_remote_wgp_health(url=self.base_url, token="test-secret-token", timeout_s=3.0)
            self.assertTrue(h_canc["busy"])
            self.assertTrue(h_canc["active_job"]["cancelling"])
            self.assertEqual(h_canc["active_job"]["phase"], "cancelling")
        finally:
            drain_gate.set()
            for _ in range(30):
                if not self.daemon_state.health_snapshot().get("busy"):
                    break
                time.sleep(0.03)
            self.daemon_state.close()
            self.daemon_state._session_factory = orig_factory

        # 5. pre_claim_remote_wgp_check pauses offline PC 2; probe_remote_wgp_health auto-wakes when PC 2 recovers idle
        orig_cfg_fn = srw.get_remote_wgp_config
        orig_health = dict(srw._health_cache)
        orig_q_act = server.queue_worker_active
        orig_cur_p = server.render_status.get("current_project")
        orig_en = dict(server.enabled_engines)
        orig_fe = set(getattr(server, "_session_failed_engines", set()))
        woken_proj = []
        srw.get_remote_wgp_config = lambda *_a, **_kw: {**srw.DEFAULT_REMOTE_WGP_CFG, "url": self.base_url, "token": "test-secret-token"}
        try:
            server.queue_worker_active = True
            server.enabled_engines["remote_wgp"] = True
            server.render_status["current_project"] = "wake_proj"
            server._session_failed_engines = set()
            with mock.patch.object(server, "wake_enabled_engine_workers", side_effect=lambda _s, sl: woken_proj.append(sl)):
                srw.get_remote_wgp_config = lambda *_a, **_kw: {**srw.DEFAULT_REMOTE_WGP_CFG, "url": "http://127.0.0.1:9", "token": ""}
                self.assertFalse(srw.pre_claim_remote_wgp_check(server))
                self.assertIn("remote_wgp", server._session_failed_engines)
                srw.get_remote_wgp_config = lambda *_a, **_kw: {**srw.DEFAULT_REMOTE_WGP_CFG, "url": self.base_url, "token": "test-secret-token"}
                h_back = srw.probe_remote_wgp_health(url=self.base_url, token="test-secret-token", timeout_s=3.0)
                self.assertTrue(h_back["online"])
                self.assertFalse(h_back["busy"])
                self.assertNotIn("remote_wgp", server._session_failed_engines)
                self.assertIn("wake_proj", woken_proj)
        finally:
            server.queue_worker_active = orig_q_act
            server.render_status["current_project"] = orig_cur_p
            server.enabled_engines.update(orig_en)
            server._session_failed_engines = orig_fe
            srw.get_remote_wgp_config = orig_cfg_fn
            with srw._health_lock:
                srw._health_cache.clear()
                srw._health_cache.update(orig_health)

        # 6. JS cancelling badge/lane state & immediate post-fail probe hook
        js_check = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const els = {};
const mk = (id) => (els[id] = els[id] || { id, innerHTML: "", textContent: "", value: "", style: {}, checked: false, disabled: false, dataset: {}, classList: { toggle(){}, add(){}, remove(){} }, addEventListener(){}, appendChild(){}, prepend(){}, insertAdjacentElement(){}, closest(){ return null; }, querySelector(){ return null; }, querySelectorAll(){ return []; } });
let testCalls = 0;
const ctx = {
  console, Math, Date, JSON, Map, Set, Array, Object, Number, String, Boolean, URLSearchParams,
  location: { search: "" }, EventSource: function(){ this.close = () => {}; },
  setTimeout, clearTimeout, setInterval: () => 99, clearInterval: () => {},
  document: { activeElement: null, hidden: false, getElementById: mk, createElement: (t) => mk("_"+t+Math.random()), querySelector: () => null, querySelectorAll: () => [] },
  fetch: async (u) => {
    if (String(u).includes("/api/remote_wgp/test")) { testCalls++; return { ok: true, json: async () => ({ success: true, health: { online: true, busy: false } }) }; }
    if (String(u).includes("/api/remote_wgp/config")) return { ok: true, json: async () => ({ success: true, config: { label: "RTX 3070", url: "http://pc2:7865" }, health: { online: true, busy: false } }) };
    return { ok: true, json: async () => ({ success: true }) };
  },
  state: { currentSlug: "p", renderQueue: [{ idx: 1, filename: "S07.mp4", output_filename: "S07", status: "queued", backend: "local", needs_render: true }], sseTaskStatuses: new Map(), activeJobs: new Map(), renderStatus: {} },
  escapeHtml: (s) => String(s), showToast(){}, renderQueueUI(){}, refreshProjectAssets(){}, resetEngineUI(){}, updateActiveProgressBarDOM(){}, setConsoleView(){}, saveProjectData: async () => {},
};
ctx.window = ctx; ctx.global = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync("work/ui/static/js/queue_engines.js", "utf8"), ctx);
vm.runInContext(fs.readFileSync("work/ui/static/js/remote_wgp_settings.js", "utf8"), ctx);
(async () => {
  await new Promise((r) => setTimeout(r, 30));
  ctx.syncMultiEngineStatusUI({
    running: false, queue_worker_active: false,
    engines: { local: { running: false, active_tasks: [] }, remote_wgp: { running: false, active_tasks: [], remote_health: { online: true, busy: true, active_job_id: "j1", active_job: { job_id: "j1", filename: "S07.mp4", cancelling: true, phase: "cancelling", raw_phase: "Cancelling on GPU..." } } }, fal: { running: false, active_tasks: [] }, minimax: { running: false, active_tasks: [] } },
  });
  const job = ctx.state.activeJobs.get("remote_wgp:ext:j1");
  assert.ok(job && job.cancelling && job.draining && job.phase === "cancelling");
  assert.ok(mk("btnCancelRemoteWgp").textContent.includes("Cancelling"));
  const beforeFailCalls = testCalls;
  ctx.handleMultiEngineSSEEvent("[QUEUE_FAIL]", { filename: "S07.mp4", backend: "remote_wgp" });
  await new Promise((r) => setTimeout(r, 320));
  assert.ok(testCalls > beforeFailCalls, "[QUEUE_FAIL] on remote_wgp must immediately re-probe PC 2");
  console.log("CANCELLING_AND_FAIL_PROBE_OK");
})().catch((e) => { console.error(e); process.exit(1); });
"""
        node_res = subprocess.run(["node", "-e", js_check], capture_output=True, text=True)
        self.assertEqual(node_res.returncode, 0, msg=f"STDOUT:\n{node_res.stdout}\nSTDERR:\n{node_res.stderr}")
        self.assertIn("CANCELLING_AND_FAIL_PROBE_OK", node_res.stdout)


if __name__ == "__main__":
    unittest.main()
