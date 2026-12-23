# -*- coding: utf-8 -*-
"""Task runner service for Web/WebSocket execution with concurrency control.

Quick commands (detect-tools, discover, refresh-branches, svn-list, history,
templates, etc.) execute **in-process** on a worker thread via the registered
``runner.cli`` handlers instead of spawning a fresh Python interpreter per call,
eliminating the ~5.5s process-startup overhead while keeping full isolation for
long-running ``stream_run`` pipelines.
"""

import asyncio
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Set, Tuple

logger = logging.getLogger(__name__)

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
RUNNER_ENTRY = SCRIPTS_DIR / "electron_runner.py"

MAX_CONCURRENT_RUNS = 4
QUICK_COMMAND_TIMEOUT = 60
_DETECT_TOOLS_CACHE_TTL = 30.0

_COMMANDS_LOADED = False
_COMMANDS_LOCK = threading.Lock()
_ENV_SETUP_LOCK = threading.Lock()


def _ensure_commands_loaded() -> None:
    global _COMMANDS_LOADED
    if _COMMANDS_LOADED:
        return
    with _COMMANDS_LOCK:
        if _COMMANDS_LOADED:
            return
        # Ensure Node 14 compatibility flag cleanup matching electron_runner.py
        node_opts = os.environ.get("NODE_OPTIONS", "")
        if "--openssl-legacy-provider" in node_opts:
            os.environ["NODE_OPTIONS"] = " ".join(
                f for f in node_opts.split() if f != "--openssl-legacy-provider"
            )
        import runner.commands  # noqa: F401
        _COMMANDS_LOADED = True


def _process_options() -> Dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": getattr(__import__("subprocess"), "CREATE_NEW_PROCESS_GROUP", 0)}
    return {"start_new_session": True}


class TaskRunnerService:
    def __init__(self, max_concurrency: int = MAX_CONCURRENT_RUNS):
        self.max_concurrency = max_concurrency
        self.active_processes: Dict[str, asyncio.subprocess.Process] = {}
        self.running_count = 0
        self.queue: asyncio.Queue = asyncio.Queue()
        self.subscribers: Set[Any] = set()
        self._quick_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}

    def _run_command_sync(self, command_name: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        _ensure_commands_loaded()
        from runner.cli import get_command

        fn = get_command(command_name)
        if fn is None:
            return {"success": False, "error": f"Unknown command: {command_name}"}

        safe_payload = payload if isinstance(payload, dict) else {}
        try:
            from tools.env_setup import apply_tools_env
            with _ENV_SETUP_LOCK:
                apply_tools_env(safe_payload)
        except Exception:
            pass

        try:
            result = fn(safe_payload)
        except Exception as exc:
            logger.exception("In-process command %s failed", command_name)
            return {"success": False, "error": str(exc)}

        if isinstance(result, dict):
            out = {"type": "result", "success": result.get("success", True)}
            out.update(result)
            return out
        return {"type": "result", "success": True, "data": result}

    async def execute_command(self, command_name: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Execute a quick command in-process on a worker thread and return the JSON result."""
        cache_key = ""
        if command_name == "detect-tools":
            try:
                cache_key = f"{command_name}:{json.dumps(payload or {}, sort_keys=True, ensure_ascii=False)}"
            except TypeError:
                cache_key = ""
            if cache_key:
                cached = self._quick_cache.get(cache_key)
                if cached and time.monotonic() < cached[0]:
                    return dict(cached[1])

        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(self._run_command_sync, command_name, payload or {}),
                timeout=QUICK_COMMAND_TIMEOUT,
            )
        except asyncio.TimeoutError:
            return {"success": False, "error": "Command timed out"}

        if cache_key and result.get("success"):
            self._quick_cache[cache_key] = (
                time.monotonic() + _DETECT_TOOLS_CACHE_TTL,
                dict(result),
            )
        return result

    async def stream_run(
        self,
        command_name: str,
        payload: Dict[str, Any],
        event_callback: Callable[[Dict[str, Any]], Any],
        exit_callback: Callable[[int], Any],
        task_id: str = "default",
    ) -> int:
        """Run a streaming pipeline command, piping line-by-line events to event_callback."""
        # Check concurrency
        if self.running_count >= self.max_concurrency:
            await event_callback({
                "type": "queue_status",
                "running": self.running_count,
                "message": f"任务已进入排队队列（当前运行中: {self.running_count}/{self.max_concurrency}）"
            })

        self.running_count += 1
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                str(RUNNER_ENTRY),
                command_name,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(SCRIPTS_DIR.parent),
                **_process_options(),
            )
            self.active_processes[task_id] = proc

            # Write stdin payload and close stdin
            input_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            if proc.stdin:
                proc.stdin.write(input_bytes)
                await proc.stdin.drain()
                proc.stdin.close()

            # Read stdout stream line by line
            async def read_stdout():
                assert proc.stdout is not None
                while True:
                    line = await proc.stdout.readline()
                    if not line:
                        break
                    line_str = line.decode("utf-8", errors="replace").strip()
                    if not line_str:
                        continue
                    try:
                        evt = json.loads(line_str)
                        await event_callback(evt)
                    except json.JSONDecodeError:
                        await event_callback({"type": "log", "level": "info", "message": line_str})

            async def read_stderr():
                assert proc.stderr is not None
                while True:
                    line = await proc.stderr.readline()
                    if not line:
                        break
                    line_str = line.decode("utf-8", errors="replace").strip()
                    if not line_str:
                        continue
                    await event_callback({"type": "log", "level": "error", "message": line_str})

            await asyncio.gather(read_stdout(), read_stderr())
            ret_code = await proc.wait()
            await exit_callback(ret_code)
            return ret_code
        except Exception as exc:
            logger.error("Error during stream_run: %s", exc)
            await event_callback({"type": "error", "message": str(exc)})
            await exit_callback(1)
            return 1
        finally:
            self.active_processes.pop(task_id, None)
            self.running_count = max(0, self.running_count - 1)

    async def stop_run(self, task_id: str = "default") -> bool:
        """Terminate an active running task."""
        proc = self.active_processes.get(task_id)
        if proc and proc.returncode is None:
            try:
                await self._terminate_process_tree(proc)
                return True
            except ProcessLookupError:
                return True
            except Exception as e:
                logger.warning("Failed to kill process for task %s: %s", task_id, e)
                return False
        return False

    async def _terminate_process_tree(self, proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is not None:
            return
        if os.name == "nt":
            killer = await asyncio.create_subprocess_exec(
                "taskkill", "/PID", str(proc.pid), "/T", "/F",
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await killer.wait()
        else:
            import signal
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                return
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()


runner_service = TaskRunnerService()
