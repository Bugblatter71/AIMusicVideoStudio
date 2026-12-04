"""Persistent single-task-per-turn local worker keeping Wan2GP warm across queue items."""

from __future__ import annotations

import json
import sys
import traceback
from pathlib import Path
from typing import Any

from .wgp_bridge import SessionRouter

JOB_DONE_PREFIX = "[LOCAL_WORKER_JOB_DONE]"
RELEASED_TAG = "[LOCAL_WORKER_RELEASED]"


def _sync_wgp_output_dir(session: Any, out_dir: Path) -> None:
    """Updates an active WanGPSession's output directory cleanly between jobs."""
    if session is None:
        return
    resolved = Path(out_dir).resolve()
    try:
        session._output_dir = resolved
    except Exception:
        pass
    ensure_rt = getattr(session, "_ensure_runtime", None)
    rt = ensure_rt() if callable(ensure_rt) else getattr(session, "_runtime", None)
    mod = getattr(rt, "module", None) if rt is not None else None
    sc = getattr(mod, "server_config", None) if mod is not None else None
    if isinstance(sc, dict):
        s_dir = str(resolved)
        for k in ("save_path", "image_save_path", "audio_save_path", "mesh_save_path"):
            if k in sc:
                sc[k] = s_dir


class WarmSessionRouter(SessionRouter):
    """SessionRouter subclass that keeps underlying Wan2GP/cloud sessions open across individual jobs."""

    def bind_context(self, ctx: Any) -> "WarmSessionRouter":
        self.ctx = ctx
        if self._session is not None:
            _sync_wgp_output_dir(self._session, ctx.renders_dir)
        return self

    def close(self) -> None:
        """Suppress per-job teardown so loaded models stay warm in RAM/VRAM."""
        return None

    def force_close(self) -> None:
        """Releases all underlying Wan2GP and cloud sessions cleanly."""
        super().close()


def run_local_worker_loop(run_args_fn=None) -> None:
    """Reads single-task JSON commands from stdin and runs each via `cli.run_pipeline_command`."""
    if run_args_fn is None:
        from .cli import run_pipeline_command
        run_args_fn = run_pipeline_command

    warm_router: WarmSessionRouter | None = None
    try:
        while True:
            raw_line = sys.stdin.readline()
            if not raw_line:
                break
            line = raw_line.strip()
            if not line:
                continue
            try:
                cmd = json.loads(line)
            except Exception as exc:
                print(f"[Local Worker Warning] Invalid JSON command: {exc}", flush=True)
                continue

            if not isinstance(cmd, dict):
                continue
            op = str(cmd.get("op") or "run").strip().lower()
            if op == "shutdown":
                break
            if op == "release":
                if warm_router is not None:
                    warm_router.force_close()
                    warm_router = None
                print(RELEASED_TAG, flush=True)
                continue
            if op != "run":
                continue

            job_id = str(cmd.get("job_id") or "")
            cmd_args = [str(a) for a in (cmd.get("cmd_args") or [])]
            exit_code = 0
            err_msg: str | None = None
            try:
                def _router_factory(ctx):
                    nonlocal warm_router
                    if warm_router is None:
                        warm_router = WarmSessionRouter(ctx)
                    else:
                        warm_router.bind_context(ctx)
                    return warm_router

                run_args_fn(cmd_args, router_factory=_router_factory)
            except SystemExit as exc:
                code = exc.code
                exit_code = int(code) if isinstance(code, int) else (0 if code is None else 1)
                if exit_code != 0:
                    err_msg = f"Exited with code {exit_code}"
            except Exception as exc:
                exit_code = 1
                err_msg = str(exc)
                traceback.print_exc()

            if exit_code != 0 and warm_router is not None:
                # Clear potentially wedged CUDA / allocator state before signaling job completion.
                warm_router.force_close()
                warm_router = None

            sys.stdout.flush()
            sys.stderr.flush()
            print(
                f"\n{JOB_DONE_PREFIX} {json.dumps({'job_id': job_id, 'exit_code': exit_code, 'error': err_msg})}",
                flush=True,
            )
    finally:
        if warm_router is not None:
            warm_router.force_close()
