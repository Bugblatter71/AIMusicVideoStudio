"""Integration tests for detached UI / Render Daemon / Local GPU Daemon split architecture."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from types import SimpleNamespace

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
WORK_DIR = WORKSPACE_ROOT / "work"
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))
if str(WORK_DIR) not in sys.path:
    sys.path.insert(0, str(WORK_DIR))

from pipeline.context import ProjectContext
from pipeline.remote_wgp_bridge import LocalDaemonWgpSession, resolve_local_wgp_settings
from pipeline.wgp_bridge import SessionRouter, execute_wgp_job
import remote_wgp_daemon
from ui import process_ctl, server


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _MockSlowHandle:
    def __init__(self, out_dir: Path, task_cfg: dict, hold_ev: threading.Event):
        self._hold_ev = hold_ev
        self._cancel_ev = threading.Event()
        self._done_ev = threading.Event()
        self._res = None
        self.events = _MockEventQueue()

        def _worker():
            try:
                self.events.push_progress("Denoising", "Step 1/2", 1, 2, 50.0)
                while not self._hold_ev.is_set() and not self._cancel_ev.is_set():
                    time.sleep(0.03)
                if self._cancel_ev.is_set():
                    self._res = SimpleNamespace(success=False, generated_files=[], errors=[SimpleNamespace(message="Cancelled")])
                    return
                ext = ".jpg" if int(task_cfg.get("image_mode", 0) or 0) == 1 else ".mp4"
                out_p = out_dir / f"mock_local_{task_cfg.get('output_filename', 'clip')}{ext}"
                out_p.parent.mkdir(parents=True, exist_ok=True)
                out_p.write_bytes(b"MOCK_VIDEO_BYTES" * 100)
                self.events.push_progress("Denoising", "Step 2/2", 2, 2, 100.0)
                self._res = SimpleNamespace(success=True, generated_files=[str(out_p)], errors=[])
            finally:
                self._done_ev.set()
                self.events.close()

        threading.Thread(target=_worker, daemon=True).start()

    def cancel(self):
        self._cancel_ev.set()

    def result(self):
        self._done_ev.wait(timeout=10.0)
        return self._res


class _MockEventQueue:
    def __init__(self):
        import queue
        self._q = queue.Queue()
        self._done = object()

    def push_progress(self, phase, raw_phase, step, total, progress):
        self._q.put(SimpleNamespace(
            kind="progress",
            data=SimpleNamespace(
                phase=phase, raw_phase=raw_phase, status=raw_phase,
                current_step=step, total_steps=total, window_index=1, window_count=1, progress=progress,
            ),
        ))

    def close(self):
        self._q.put(self._done)

    def iter_with_heartbeats(self, timeout=0.1):
        import queue
        while True:
            try:
                item = self._q.get(timeout=timeout)
            except queue.Empty:
                yield None
                continue
            if item is self._done:
                break
            yield item


class _MockLocalSession:
    def __init__(self, out_dir: Path, hold_ev: threading.Event):
        self.out_dir = out_dir
        self.hold_ev = hold_ev
        self.submitted: list[dict] = []
        self.closed = False

    def get_default_settings(self, model_type: str) -> dict:
        return {"model_type": model_type, "num_inference_steps": 6}

    def submit_task(self, cfg: dict):
        self.submitted.append(dict(cfg))
        return _MockSlowHandle(self.out_dir, cfg, self.hold_ev)

    def cancel(self):
        pass

    def close(self):
        self.closed = True


def _http_req(url: str, method: str = "GET", payload: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    hdrs = {"User-Agent": "TestClient/1.0"}
    if payload is not None:
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=15.0) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return int(resp.status), (json.loads(raw) if raw.strip() else {})


class TestDetachedRenderSplit(unittest.TestCase):
    def setUp(self):
        self._tmp = Path(tempfile.mkdtemp(prefix="mvg_split_"))
        self._procs: list[subprocess.Popen] = []

    def tearDown(self):
        rt_dir = self._tmp / "runtime"
        if rt_dir.is_dir():
            for jf in rt_dir.glob("*.json"):
                try:
                    rec = json.loads(jf.read_text(encoding="utf-8"))
                    pid = rec.get("pid") if isinstance(rec, dict) else None
                    if pid and process_ctl.is_pid_alive(pid):
                        process_ctl.terminate_pid_tree(pid, timeout_s=2.0)
                except Exception:
                    pass
        for p in self._procs:
            try:
                if p.poll() is None:
                    process_ctl.terminate_pid_tree(p.pid, timeout_s=2.0)
                if p.poll() is None:
                    p.wait(timeout=2.0)
            except Exception:
                pass
            if getattr(p, "stdout", None) is not None:
                try:
                    p.stdout.close()
                except Exception:
                    pass
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_01_local_daemon_direct_paths_and_unload_restart(self):
        """Local loopback remote_wgp_daemon reuses local paths directly, supports /v1/unload, and tags backend local."""
        hold_ev = threading.Event()
        hold_ev.set()
        sessions: list[_MockLocalSession] = []

        def _factory(out_dir: Path):
            s = _MockLocalSession(out_dir, hold_ev)
            sessions.append(s)
            return s

        httpd, _ = remote_wgp_daemon.create_daemon_server(
            host="127.0.0.1",
            port=0,
            token="loc-tok",
            cache_dir=self._tmp / "wgp_cache",
            session_factory=_factory,
        )
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{httpd.server_address[1]}"
        try:
            img_in = self._tmp / "input_anchor.jpg"
            img_in.write_bytes(b"FAKE_ANCHOR_IMG")

            sess = LocalDaemonWgpSession(None, base_url=url, token="loc-tok")
            self.assertEqual(sess.upload_asset(img_in), str(img_in.resolve()))

            proj_dir = self._tmp / "proj_local"
            (proj_dir / "work" / "renders").mkdir(parents=True)
            (proj_dir / "work" / "jobs").mkdir(parents=True)
            cfg_p = proj_dir / "proj_local.json"
            cfg_p.write_text(json.dumps({
                "project": {"name": "proj_local", "resolution": "832x480"},
                "anchors": [],
                "scenes": [],
            }), encoding="utf-8")
            ctx = ProjectContext(cfg_p)

            orig_env_url = os.environ.get("LOCAL_WGP_URL")
            orig_env_tok = os.environ.get("LOCAL_WGP_TOKEN")
            os.environ["LOCAL_WGP_URL"] = url
            os.environ["LOCAL_WGP_TOKEN"] = "loc-tok"
            try:
                router = SessionRouter(ctx)
                self.assertIsInstance(router.get(), LocalDaemonWgpSession)
                res, was_cancelled, _ = execute_wgp_job(
                    ctx, router.get(),
                    {"prompt": "test", "image_start": str(img_in), "output_filename": "S01_solo_832x480"},
                    1, 1, "S01_solo_832x480.mp4", "scene", "MISSING FILE",
                )
                self.assertFalse(was_cancelled)
                self.assertTrue(res.success)
                self.assertTrue(Path(res.generated_files[0]).is_file())
                self.assertEqual(sessions[0].submitted[0]["image_start"], str(img_in.resolve()))
                eng_st = json.loads((proj_dir / "work" / "jobs" / "engine_status_local__S01_solo_832x480.json").read_text(encoding="utf-8"))
                self.assertEqual(eng_st.get("backend"), "local")
            finally:
                if orig_env_url is None:
                    os.environ.pop("LOCAL_WGP_URL", None)
                else:
                    os.environ["LOCAL_WGP_URL"] = orig_env_url
                if orig_env_tok is None:
                    os.environ.pop("LOCAL_WGP_TOKEN", None)
                else:
                    os.environ["LOCAL_WGP_TOKEN"] = orig_env_tok

            c_u, b_u = _http_req(f"{url}/v1/unload", method="POST", payload={}, headers={"X-Worker-Token": "loc-tok"})
            self.assertEqual(c_u, 200)
            self.assertTrue(b_u.get("unloaded"))
            self.assertTrue(sessions[0].closed)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_02_multiprocess_ui_restart_preserves_render_daemon(self):
        """Killing & restarting UI Server subprocess mid-render leaves Render Daemon running and re-attaches status/SSE."""
        projs_dir = self._tmp / "projects"
        backup_dir = self._tmp / "backup"
        slug = "demo_split"
        pdir = projs_dir / slug
        (pdir / "work" / "renders").mkdir(parents=True)
        (pdir / "work" / "jobs").mkdir(parents=True)
        cfg_p = pdir / f"{slug}.json"
        cfg_p.write_text(json.dumps({
            "project": {"name": "Demo Split", "fps": 24, "total_duration": 3.0, "resolution": "832x480"},
            "anchors": [{"id": "A01", "filename": "A01_test.jpg", "prompt": "a hero"}],
            "scenes": [
                {"id": "S01", "start": 0.0, "end": 1.5, "mode": "solo", "anchor": "A01", "prompt": "scene one"},
                {"id": "S02", "start": 1.5, "end": 3.0, "mode": "solo", "anchor": "A01", "prompt": "scene two"},
            ],
        }, indent=2), encoding="utf-8")

        rd_port = _pick_free_port()
        ui_port_1 = _pick_free_port()
        ui_port_2 = _pick_free_port()
        rd_tok = "split-rd-test-tok"
        rd_url = f"http://127.0.0.1:{rd_port}"

        base_env = os.environ.copy()
        base_env["MVG_PROJECTS_DIR"] = str(projs_dir)
        base_env["MVG_BACKUP_DIR"] = str(backup_dir)
        base_env["MVG_RUNTIME_DIR"] = str(self._tmp / "runtime")
        base_env["MVG_NO_BROWSER"] = "1"
        base_env["PYTHONUNBUFFERED"] = "1"

        # 1. Start detached Render Daemon subprocess in --dummy mode
        rd_proc = subprocess.Popen(
            [
                sys.executable, "-u", str(WORK_DIR / "ui" / "render_daemon.py"),
                "--host", "127.0.0.1", "--port", str(rd_port), "--token", rd_tok,
                "--dummy", "--no-local-gpu-daemon", "--record-name", "test_rd_split",
            ],
            cwd=str(WORKSPACE_ROOT), env=base_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        self._procs.append(rd_proc)
        rd_health = process_ctl.wait_for_health(f"{rd_url}/v1/render/health", headers={"X-Render-Token": rd_tok}, proc=rd_proc, timeout_s=12.0)
        self.assertIsNotNone(rd_health, "Render Daemon failed to start")

        # 2. Start UI Server #1 subprocess connected to Render Daemon
        ui_env_1 = dict(base_env)
        ui_env_1["MVG_RENDER_URL"] = rd_url
        ui_env_1["MVG_RENDER_TOKEN"] = rd_tok
        ui_proc_1 = subprocess.Popen(
            [sys.executable, "-u", str(WORK_DIR / "ui" / "server.py"), "--port", str(ui_port_1), "--dummy"],
            cwd=str(WORKSPACE_ROOT), env=ui_env_1, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        self._procs.append(ui_proc_1)
        ui_url_1 = f"http://127.0.0.1:{ui_port_1}"
        ui_h1 = process_ctl.wait_for_health(f"{ui_url_1}/api/system/health", proc=ui_proc_1, timeout_s=12.0)
        if ui_h1 is None:
            out_log = ""
            if ui_proc_1.poll() is not None and ui_proc_1.stdout:
                out_log = ui_proc_1.stdout.read().decode("utf-8", errors="replace")
            self.fail(f"UI Server #1 failed to start (rc={ui_proc_1.poll()}): {out_log}")
        self.assertTrue(ui_h1.get("render_daemon", {}).get("online"))

        # 3. Kick off dummy render queue via UI Server #1
        c_start, res_start = _http_req(f"{ui_url_1}/api/render/start", method="POST", payload={"slug": slug, "args": []})
        self.assertEqual(c_start, 200)
        self.assertTrue(res_start.get("queued"))

        # Confirm Render Daemon is running before UI #1 dies
        c_st1, st1 = _http_req(f"{ui_url_1}/api/render/status")
        self.assertEqual(c_st1, 200)
        self.assertTrue(st1.get("running") or st1.get("queue_worker_active"))

        # 4. Kill UI Server #1 abruptly mid-render!
        rd_pid_before = ui_h1["render_daemon"]["pid"]
        ui_proc_1.terminate()
        ui_proc_1.wait(timeout=5.0)

        # Render Daemon PID MUST still be alive!
        c_rh, rh_mid = _http_req(f"{rd_url}/v1/render/health", headers={"X-Render-Token": rd_tok})
        self.assertEqual(c_rh, 200)
        self.assertEqual(rh_mid["pid"], rd_pid_before)

        # 5. Start fresh UI Server #2 connected to SAME Render Daemon
        ui_proc_2 = subprocess.Popen(
            [sys.executable, "-u", str(WORK_DIR / "ui" / "server.py"), "--port", str(ui_port_2), "--dummy"],
            cwd=str(WORKSPACE_ROOT), env=ui_env_1, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        self._procs.append(ui_proc_2)
        ui_url_2 = f"http://127.0.0.1:{ui_port_2}"
        ui_h2 = process_ctl.wait_for_health(f"{ui_url_2}/api/system/health", proc=ui_proc_2, timeout_s=12.0)
        self.assertIsNotNone(ui_h2, "UI Server #2 failed to start")
        self.assertEqual(ui_h2["render_daemon"]["pid"], rd_pid_before)

        # Wait for dummy render queue on Render Daemon to finish cleanly through UI #2!
        dl = time.time() + 25.0
        final_st = {}
        while time.time() < dl:
            _, final_st = _http_req(f"{ui_url_2}/api/render/status")
            if not final_st.get("running") and not final_st.get("queue_worker_active"):
                break
            time.sleep(0.2)
        self.assertFalse(final_st.get("running") or final_st.get("queue_worker_active"), f"Render did not complete: {final_st}")

        # Verify SSE proxy on restarted UI #2 replays logs from the Render Daemon!
        req = urllib.request.Request(f"{ui_url_2}/api/render/events")
        sse_lines: list[str] = []
        with urllib.request.urlopen(req, timeout=5.0) as sse_resp:
            for _ in range(30):
                raw = sse_resp.readline().decode("utf-8", errors="replace").strip()
                if raw:
                    sse_lines.append(raw)
                if any("[Studio UI Queue]" in ln or "[Status]" in ln for ln in sse_lines):
                    break
        self.assertTrue(sse_lines, "Expected proxied SSE events from Render Daemon on restarted UI server")

        # Verify rendered files landed on disk even though UI Server #1 died mid-render
        c_q, q_res = _http_req(f"{ui_url_2}/api/project/{slug}/queue")
        self.assertEqual(c_q, 200)
        self.assertTrue(all(it.get("status") in ("completed", "skipped") for it in q_res.get("queue", [])))

    def test_03_auto_spawn_render_daemon_and_http_restart_ui(self):
        """Starting server.py alone auto-spawns detached Render Daemon; POST /api/system/restart_ui restarts ONLY UI PID."""
        projs_dir = self._tmp / "projects"
        backup_dir = self._tmp / "backup"
        slug = "auto_split"
        pdir = projs_dir / slug
        (pdir / "work" / "renders").mkdir(parents=True)
        (pdir / "work" / "jobs").mkdir(parents=True)
        (pdir / f"{slug}.json").write_text(json.dumps({
            "project": {"name": "Auto Split", "fps": 24, "total_duration": 2.0, "resolution": "832x480"},
            "anchors": [{"id": "A01", "filename": "A01_test.jpg", "prompt": "a hero"}],
            "scenes": [{"id": "S01", "start": 0.0, "end": 2.0, "mode": "solo", "anchor": "A01", "prompt": "scene one"}],
        }, indent=2), encoding="utf-8")

        ui_port = _pick_free_port()
        rd_port = _pick_free_port()
        env = os.environ.copy()
        env["MVG_PROJECTS_DIR"] = str(projs_dir)
        env["MVG_BACKUP_DIR"] = str(backup_dir)
        env["MVG_RUNTIME_DIR"] = str(self._tmp / "runtime")
        env["MVG_NO_BROWSER"] = "1"
        env["MVG_UI_WRAPPER"] = "0"
        env["PYTHONUNBUFFERED"] = "1"
        env.pop("MVG_RENDER_URL", None)
        env.pop("MVG_RENDER_TOKEN", None)

        ui_proc = subprocess.Popen(
            [sys.executable, "-u", str(WORK_DIR / "ui" / "server.py"), "--port", str(ui_port), "--render-port", str(rd_port), "--dummy"],
            cwd=str(WORKSPACE_ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        self._procs.append(ui_proc)
        ui_url = f"http://127.0.0.1:{ui_port}"
        h1 = process_ctl.wait_for_health(f"{ui_url}/api/system/health", proc=ui_proc, timeout_s=15.0)
        self.assertIsNotNone(h1, "server.py failed to start with auto-spawned Render Daemon")
        old_ui_pid = h1["ui_server"]["pid"]
        old_rd_pid = h1["render_daemon"]["pid"]
        self.assertNotEqual(old_ui_pid, old_rd_pid)
        self.assertTrue(h1["render_daemon"]["online"])

        # Start render, trigger self-restart via HTTP endpoint, verify UI gets NEW PID while Render Daemon keeps SAME PID!
        _http_req(f"{ui_url}/api/render/start", method="POST", payload={"slug": slug, "args": []})
        c_rst, rst_res = _http_req(f"{ui_url}/api/system/restart_ui", method="POST", payload={})
        self.assertEqual(c_rst, 200)
        self.assertTrue(rst_res.get("restarting"))

        dl = time.time() + 15.0
        h2 = None
        while time.time() < dl:
            try:
                c2, d2 = process_ctl.http_json(f"{ui_url}/api/system/health", timeout_s=1.0)
                if c2 == 200 and d2.get("ok") and d2["ui_server"]["pid"] != old_ui_pid:
                    h2 = d2
                    break
            except Exception:
                pass
            time.sleep(0.2)
        self.assertIsNotNone(h2, "Restarted UI server never came back with new PID")
        self.assertNotEqual(h2["ui_server"]["pid"], old_ui_pid)
        self.assertEqual(h2["render_daemon"]["pid"], old_rd_pid)

        # Wait for render completion after UI restart
        dl_done = time.time() + 20.0
        st_done = {}
        while time.time() < dl_done:
            _, st_done = _http_req(f"{ui_url}/api/render/status")
            if not st_done.get("running") and not st_done.get("queue_worker_active"):
                break
            time.sleep(0.2)
        self.assertFalse(st_done.get("running") or st_done.get("queue_worker_active"))
        _, q_after = _http_req(f"{ui_url}/api/project/{slug}/queue")
        self.assertEqual(q_after["queue"][0]["status"], "completed")

    def test_04_stale_dead_daemon_records_and_preboot_status_ignored(self):
        """Stale dead daemon records must not block Render Daemon startup, and pre-boot rendering status must not ghost."""
        projs_dir = self._tmp / "projects"
        backup_dir = self._tmp / "backup"
        rt_dir = self._tmp / "runtime"
        slug = "stale_boot_proj"
        pdir = projs_dir / slug
        (pdir / "work" / "renders").mkdir(parents=True)
        (pdir / "work" / "jobs").mkdir(parents=True)
        rt_dir.mkdir(parents=True, exist_ok=True)
        (pdir / f"{slug}.json").write_text(json.dumps({
            "project": {"name": "Stale Boot", "fps": 24, "total_duration": 2.0, "resolution": "832x480"},
            "anchors": [{"id": "A01", "filename": "A01_test.jpg", "prompt": "hero"}],
            "scenes": [{"id": "S01", "start": 0.0, "end": 2.0, "mode": "solo", "anchor": "A01", "prompt": "shot"}],
        }, indent=2), encoding="utf-8")

        dead_port = _pick_free_port()
        dead_rd_port = _pick_free_port()
        (rt_dir / "local_wgp_daemon.json").write_text(json.dumps({
            "role": "local_wgp_daemon", "pid": 999999, "host": "127.0.0.1", "port": dead_port,
            "url": f"http://127.0.0.1:{dead_port}", "token": "dead", "started_at": time.time() - 600.0,
        }), encoding="utf-8")
        (rt_dir / "render_daemon.json").write_text(json.dumps({
            "role": "render_daemon", "pid": 999998, "host": "127.0.0.1", "port": dead_rd_port,
            "url": f"http://127.0.0.1:{dead_rd_port}", "token": "dead", "started_at": time.time() - 600.0,
        }), encoding="utf-8")
        preboot_ts = time.time() - 30.0
        (pdir / "work" / "jobs" / "engine_status_local.json").write_text(json.dumps({
            "state": "rendering", "backend": "local", "filename": "S01_solo_832x480.mp4",
            "output_filename": "S01_solo_832x480", "pct": 68.0, "started_at": preboot_ts - 60.0, "updated_at": preboot_ts,
        }), encoding="utf-8")

        ui_port = _pick_free_port()
        rd_port = _pick_free_port()
        env = os.environ.copy()
        env["MVG_PROJECTS_DIR"] = str(projs_dir)
        env["MVG_BACKUP_DIR"] = str(backup_dir)
        env["MVG_RUNTIME_DIR"] = str(rt_dir)
        env["MVG_NO_BROWSER"] = "1"
        env["MVG_UI_WRAPPER"] = "0"
        env["PYTHONUNBUFFERED"] = "1"
        env.pop("MVG_RENDER_URL", None)
        env.pop("MVG_RENDER_TOKEN", None)

        ui_proc = subprocess.Popen(
            [sys.executable, "-u", str(WORK_DIR / "ui" / "server.py"), "--port", str(ui_port), "--render-port", str(rd_port), "--dummy"],
            cwd=str(WORKSPACE_ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        self._procs.append(ui_proc)
        ui_url = f"http://127.0.0.1:{ui_port}"
        h = process_ctl.wait_for_health(f"{ui_url}/api/system/health", proc=ui_proc, timeout_s=15.0)
        self.assertIsNotNone(h, "Render Daemon must start cleanly even when stale dead service records exist")
        self.assertTrue(h["ui_server"]["render_daemon_proxy"])
        self.assertTrue(h["render_daemon"]["online"])
        self.assertFalse((rt_dir / "local_wgp_daemon.json").exists(), "Dead local_wgp_daemon record must be pruned")

        _, st = _http_req(f"{ui_url}/api/render/status")
        self.assertFalse(st.get("running"), "Pre-boot crashed engine_status_local.json must not ghost as active render")
        self.assertFalse((st.get("engines") or {}).get("local", {}).get("running"))

    def test_05_local_daemon_default_timeout_7200s(self):
        """Local GPU daemon defaults to 7200s while preserving local_config and env overrides."""
        orig_timeout = os.environ.get("LOCAL_WGP_TIMEOUT_S")
        clean_root = self._tmp / "clean_root"
        clean_root.mkdir(parents=True, exist_ok=True)
        try:
            os.environ.pop("LOCAL_WGP_TIMEOUT_S", None)
            cfg_default = resolve_local_wgp_settings(clean_root)
            self.assertEqual(cfg_default["timeout_s"], 7200.0)

            proj_dir = clean_root / "projects" / "timeout_proj"
            (proj_dir / "work" / "renders").mkdir(parents=True, exist_ok=True)
            cfg_p = proj_dir / "timeout_proj.json"
            cfg_p.write_text(json.dumps({
                "project": {"name": "timeout_proj", "resolution": "832x480"},
                "anchors": [],
                "scenes": [],
            }), encoding="utf-8")
            ctx = ProjectContext(cfg_p)
            sess_default = LocalDaemonWgpSession(ctx, base_url="http://127.0.0.1:7864", token="loc-tok")
            self.assertEqual(sess_default.timeout_s, 7200.0)

            (clean_root / "local_config.json").write_text(
                json.dumps({"local_wgp": {"timeout_s": 5400}}),
                encoding="utf-8",
            )
            self.assertEqual(resolve_local_wgp_settings(clean_root)["timeout_s"], 5400.0)

            os.environ["LOCAL_WGP_TIMEOUT_S"] = "9000"
            self.assertEqual(resolve_local_wgp_settings(clean_root)["timeout_s"], 9000.0)

            os.environ["LOCAL_WGP_TIMEOUT_S"] = "10"
            self.assertEqual(resolve_local_wgp_settings(clean_root)["timeout_s"], 60.0)
        finally:
            if orig_timeout is None:
                os.environ.pop("LOCAL_WGP_TIMEOUT_S", None)
            else:
                os.environ["LOCAL_WGP_TIMEOUT_S"] = orig_timeout


if __name__ == "__main__":
    unittest.main(verbosity=2)
