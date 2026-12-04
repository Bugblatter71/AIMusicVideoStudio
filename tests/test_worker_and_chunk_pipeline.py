"""Offline unit tests for ChunkNormPipeline and persistent single-task local worker."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_ROOT = Path(__file__).resolve().parents[1]
_WORK = _ROOT / "work"
if str(_WORK) not in sys.path:
    sys.path.insert(0, str(_WORK))
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


class TestChunkNormPipeline(unittest.TestCase):
    def test_01_overlaps_cpu_norm_with_gpu_and_preserves_cuts(self):
        from pipeline import seam_pipeline

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            c1, c2, c3 = tmp / "c01.mp4", tmp / "c02.mp4", tmp / "c03.mp4"
            for p in (c1, c2, c3):
                p.write_bytes(b"mp4data")

            calls: list[tuple[str, str, float]] = []
            c2_started = threading.Event()

            def _fake_energy(_ff, path: Path) -> float:
                return 0.25 if path == c1 else 0.75

            def _fake_norm(_ff, src: Path, out: Path, prev_final_clip=None, baseline_texture_energy=None, **_kw):
                calls.append((src.name, prev_final_clip.name if prev_final_clip else "", float(baseline_texture_energy or 0.0)))
                if src == c2:
                    c2_started.set()
                    time.sleep(0.08)
                out.write_bytes(b"norm:" + src.read_bytes())
                return out

            with (
                mock.patch.object(seam_pipeline, "measure_laplacian_texture_energy", side_effect=_fake_energy),
                mock.patch.object(seam_pipeline, "normalize_chunk_against_predecessor", side_effect=_fake_norm),
            ):
                pipe = seam_pipeline.ChunkNormPipeline(Path("ffmpeg"), tmp, seam_settings={"texture_clamp": True})
                try:
                    pipe.enqueue(1, c1, is_cut=False)
                    pipe.enqueue(2, c2, is_cut=False)
                    # Background thread should begin c02 normalization before GPU submits c03
                    self.assertTrue(c2_started.wait(timeout=1.5), "ChunkNormPipeline did not start c02 in background")
                    pipe.enqueue(3, c3, is_cut=True)
                    res = pipe.finish()
                finally:
                    pipe.close(cleanup_files=True)

            self.assertEqual(len(res), 3)
            self.assertEqual(res[0], c1)
            self.assertEqual(res[2], c3, "Hard cut chunk c03 should remain untouched as new baseline")
            self.assertEqual(calls, [("c02.mp4", "c01.mp4", 0.25)])
            self.assertFalse(pipe.tmp_dir.exists())

    def test_02_stitch_skips_re_norm_when_pre_normalized_clips_given(self):
        from pipeline import seam_normalize

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            c1, c2 = tmp / "c01.mp4", tmp / "c02.mp4"
            p1, p2 = tmp / "n01.mp4", tmp / "n02.mp4"
            for p in (c1, c2, p1, p2):
                p.write_bytes(b"x" * 2048)
            out = tmp / "scene.mp4"

            def _fake_run(cmd, **_kw):
                Path(cmd[-1]).write_bytes(b"stitched" * 300)
                return SimpleNamespace(returncode=0, stderr=b"")

            with (
                mock.patch.object(seam_normalize, "normalize_chunk_against_predecessor", side_effect=AssertionError("Should not re-normalize")),
                mock.patch.object(seam_normalize.subprocess, "run", side_effect=_fake_run),
            ):
                ok = seam_normalize.stitch_seamless_chunks(
                    Path("ffmpeg"), [c1, c2], out, pre_normalized_clips=[p1, p2],
                )
            self.assertTrue(ok)
            self.assertTrue(out.is_file())


class TestPersistentLocalWorker(unittest.TestCase):
    def test_01_reuses_single_worker_pid_across_two_tasks_then_shuts_down(self):
        from ui import server, server_local_worker

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            proj_dir = tmp / "projects" / "demo"
            (proj_dir / "work" / "jobs").mkdir(parents=True, exist_ok=True)
            cfg = proj_dir / "demo.json"
            cfg.write_text("{}", encoding="utf-8")

            runner = tmp / "fake_runner.py"
            runner.write_text(
                "\n".join([
                    "import json, os, sys",
                    "seen = []",
                    "for raw in sys.stdin:",
                    "    line = raw.strip()",
                    "    if not line:",
                    "        continue",
                    "    cmd = json.loads(line)",
                    "    if cmd.get('op') == 'shutdown':",
                    "        break",
                    "    seen.append(cmd['cmd_args'][1])",
                    "    print(f'PID={os.getpid()} TARGET={cmd[\"cmd_args\"][1]} SEEN={len(seen)}', flush=True)",
                    "    print(f'\\n[LOCAL_WORKER_JOB_DONE] {json.dumps({\"job_id\": cmd[\"job_id\"], \"exit_code\": 0, \"error\": None})}', flush=True)",
                ]),
                encoding="utf-8",
            )

            logs: list[str] = []
            fake_srv = SimpleNamespace(
                WORKSPACE_ROOT=tmp,
                PROJECTS_DIR=tmp / "projects",
                RUNNER_SCRIPT=runner,
                resolve_engine_python=lambda: sys.executable,
                broadcast_log=logs.append,
                render_lock=threading.Lock(),
                render_status={"running": False, "exit_code": None, "current_project": None, "args": [], "start_time": None},
                queue_worker_active=True,
                active_process=None,
                dummy_render_mode=False,
                engine_slots={"local": {"local#1": {"running": True, "stop_requested": False, "active_process": None}}, "fal": {}, "minimax": {}},
                engine_workers={"local": {"running": True, "stop_requested": False, "active_process": None}, "fal": {"running": False, "stop_requested": False, "active_process": None}, "minimax": {"running": False, "stop_requested": False, "active_process": None}},
            )

            try:
                with mock.patch.object(server_local_worker, "_wgp_config_mtime", side_effect=[100, 100, 200]):
                    c1 = server_local_worker.execute_local_persistent_task(
                        fake_srv, [str(cfg), "S01", "--skip-anchors"], "demo", slot_id="local#1", target_filename="S01_solo",
                    )
                    c2 = server_local_worker.execute_local_persistent_task(
                        fake_srv, [str(cfg), "S02", "--skip-anchors"], "demo", slot_id="local#1", target_filename="S02_solo",
                    )
                    c3 = server_local_worker.execute_local_persistent_task(
                        fake_srv, [str(cfg), "S03", "--skip-anchors"], "demo", slot_id="local#1", target_filename="S03_solo",
                    )
                self.assertEqual((c1, c2, c3), (0, 0, 0))
                pid_lines = [l for l in logs if "PID=" in l]
                self.assertEqual(len(pid_lines), 3)
                pids = [l.split("PID=")[1].split()[0] for l in pid_lines]
                self.assertEqual(pids[0], pids[1], "Jobs 1 and 2 must run in the exact same persistent worker PID")
                self.assertIn("SEEN=2", pid_lines[1])
                self.assertNotEqual(pids[1], pids[2], "Editing wgp_config.json mtime must recycle into a fresh PID on job 3")
                self.assertIn("SEEN=1", pid_lines[2])
            finally:
                server_local_worker.shutdown_persistent_local_worker(fake_srv, terminate_wait_s=1.0)
            self.assertIsNone(server_local_worker._get_state(fake_srv).proc)

    def test_02_warm_session_router_keeps_session_across_jobs_and_resets_on_error(self):
        from pipeline import local_worker

        created: list[str] = []
        closed: list[str] = []

        class _FakeWgp:
            def __init__(self, out_dir: Path):
                self._output_dir = out_dir
                self._cfg = {"save_path": str(out_dir)}
                self._rt = SimpleNamespace(module=SimpleNamespace(server_config=self._cfg))

            def _ensure_runtime(self):
                return self._rt

            def close(self):
                closed.append("wgp_closed")

        def _fake_lazy_get(self):
            if self._session is None:
                created.append(str(self.ctx.renders_dir))
                self._session = _FakeWgp(self.ctx.renders_dir)
            return self._session

        ctx1 = SimpleNamespace(wgp_root=Path("."), renders_dir=Path("/tmp/r1"))
        ctx2 = SimpleNamespace(wgp_root=Path("."), renders_dir=Path("/tmp/r2"))

        with mock.patch.object(local_worker.SessionRouter, "get", _fake_lazy_get):
            wr = local_worker.WarmSessionRouter(ctx1)
            s1 = wr.get()
            wr.close()  # Must be a no-op per job
            self.assertEqual(closed, [])
            wr.bind_context(ctx2)
            s2 = wr.get()
            self.assertIs(s1, s2)
            self.assertEqual(s2._cfg["save_path"], str(Path("/tmp/r2").resolve()))
            wr.force_close()
            self.assertEqual(closed, ["wgp_closed"])

    def test_03_local_worker_loop_runs_two_jobs_and_recycles_on_error(self):
        import io
        from pipeline import local_worker

        seen: list[tuple[list[str], object]] = []

        def _fake_run_args(cmd_args, router_factory=None):
            ctx = SimpleNamespace(wgp_root=Path("."), renders_dir=Path("/tmp/r_test"))
            rtr = router_factory(ctx)
            seen.append((list(cmd_args), rtr))
            if "FAIL" in cmd_args:
                raise RuntimeError("cuda oom boom")

        stdin_buf = io.StringIO(
            json.dumps({"op": "run", "job_id": "j1", "cmd_args": ["cfg.json", "S01"]}) + "\n"
            + json.dumps({"op": "run", "job_id": "j2", "cmd_args": ["cfg.json", "FAIL"]}) + "\n"
            + json.dumps({"op": "shutdown"}) + "\n"
        )
        out_buf = io.StringIO()
        with (
            mock.patch.object(sys, "stdin", stdin_buf),
            mock.patch.object(sys, "stdout", out_buf),
            mock.patch.object(sys, "stderr", out_buf),
            mock.patch.object(local_worker.WarmSessionRouter, "force_close") as m_force,
        ):
            local_worker.run_local_worker_loop(run_args_fn=_fake_run_args)

        self.assertEqual(len(seen), 2)
        self.assertIs(seen[0][1], seen[1][1])
        self.assertGreaterEqual(m_force.call_count, 1)
        done_lines = [l for l in out_buf.getvalue().splitlines() if l.startswith(local_worker.JOB_DONE_PREFIX)]
        self.assertEqual(len(done_lines), 2)
        p1 = json.loads(done_lines[0].split(" ", 1)[1])
        p2 = json.loads(done_lines[1].split(" ", 1)[1])
        self.assertEqual((p1["job_id"], p1["exit_code"]), ("j1", 0))
        self.assertEqual((p2["job_id"], p2["exit_code"]), ("j2", 1))
        self.assertIn("cuda oom boom", p2["error"])


class TestStateHashesSync(unittest.TestCase):
    def test_save_state_hashes_keeps_tasks_authoritative_over_stale_task_hashes(self):
        from pipeline.context import ProjectContext
        from pipeline.takes import save_state_hashes_data

        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            (pdir / "work" / "jobs").mkdir(parents=True)
            cfg = pdir / "demo.json"
            cfg.write_text(json.dumps({"project": {"name": "demo"}, "scenes": [], "anchors": {}}), encoding="utf-8")
            ctx = ProjectContext(cfg)
            seed = {
                "tasks": {"S01_solo": "new_hash_01", "S02_solo": "old_hash_02"},
                "task_hashes": {"S01_solo": "stale_hash_01", "S02_solo": "old_hash_02"},
            }
            (pdir / "work" / "state_hashes.json").write_text(json.dumps(seed), encoding="utf-8")
            (pdir / "work" / "jobs" / "state_hashes.json").write_text(json.dumps(seed), encoding="utf-8")

            # 1. save_state_hashes_data must never revert tasks back to stale task_hashes
            data = json.loads((pdir / "work" / "jobs" / "state_hashes.json").read_text(encoding="utf-8"))
            save_state_hashes_data(pdir, data)
            reloaded = json.loads((pdir / "work" / "state_hashes.json").read_text(encoding="utf-8"))
            self.assertEqual(reloaded["tasks"]["S01_solo"], "new_hash_01")
            self.assertEqual(reloaded["task_hashes"]["S01_solo"], "new_hash_01")

            # 2. Partial ProjectContext.save_state_hashes on tasks mirrors into task_hashes
            st = ctx.load_state_hashes()
            st["tasks"]["S02_solo"] = "new_hash_02"
            ctx.save_state_hashes(st, updated_keys={"S02_solo"})
            for hp in (pdir / "work" / "state_hashes.json", pdir / "work" / "jobs" / "state_hashes.json"):
                on_disk = json.loads(hp.read_text(encoding="utf-8"))
                self.assertEqual(on_disk["tasks"]["S02_solo"], "new_hash_02")
                self.assertEqual(on_disk["task_hashes"]["S02_solo"], "new_hash_02")
                self.assertEqual(on_disk["tasks"]["S01_solo"], "new_hash_01")


if __name__ == "__main__":
    unittest.main()
