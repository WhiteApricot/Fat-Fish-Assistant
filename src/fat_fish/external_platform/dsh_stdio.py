"""Bounded stdio transport for an explicitly configured DSH SDK process."""

import asyncio
import json
import os
import signal
import subprocess
import sys

from fat_fish.external_platform.linux_tool_group import LinuxToolGroup
from fat_fish.external_platform.process_priority import ProcessCleanupUnconfirmed, background_argv


class DshProtocolError(RuntimeError):
    pass


class DshRpcError(RuntimeError):
    def __init__(self, code):
        super().__init__(f"DSH RPC request failed ({code})")
        self.code = code


class DshStdio:
    def __init__(self, argv, *, cwd, env, timeout: float = 25, reverse=None, preamble=None,
                 initialize_timeout=None, shutdown_timeout=None):
        if not argv or not 0 < timeout <= 300:
            raise ValueError("DSH executable and bounded timeout are required")
        self.argv = tuple(argv)
        self.cwd = cwd
        self.env = dict(env)
        self.timeout = timeout
        for phase_timeout in (initialize_timeout, shutdown_timeout):
            if phase_timeout is not None and not 0 < phase_timeout <= 300:
                raise ValueError("DSH phase timeout must be bounded")
        self._initialize_timeout = initialize_timeout
        self._shutdown_timeout = shutdown_timeout
        self._reverse = reverse
        self._preamble = preamble
        self._process = None
        self._lock = asyncio.Lock()
        self._request_id = 0
        self._job = None
        self._linux_group = None

    async def __aenter__(self):
        async with self._lock:
            if self._process is not None:
                raise RuntimeError("DSH transport already started")
            options = ({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt"
                       else {"start_new_session": True})
            argv = background_argv(self.argv)
            if os.name == "nt":
                from fat_fish.external_platform.windows_job import WAIT_AND_LAUNCH, WindowsJob

                argv = (sys.executable, "-I", "-c", WAIT_AND_LAUNCH, *argv)
            self._linux_group = LinuxToolGroup.create()
            if self._linux_group is not None:
                argv = self._linux_group.command(argv)
            try:
                self._process = await asyncio.create_subprocess_exec(
                    *argv, cwd=self.cwd, env=self.env, stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                    limit=1024 * 1024, **options,
                )
            except BaseException:
                if self._linux_group is not None:
                    try:
                        await asyncio.to_thread(self._linux_group.close)
                    except OSError as error:
                        raise ProcessCleanupUnconfirmed("DSH launch cleanup could not be confirmed") from error
                    self._linux_group = None
                raise
            try:
                if os.name == "nt":
                    self._job = WindowsJob(self._process.pid)
                    self._process.stdin.write(b"R")
                if self._preamble is not None:
                    self._process.stdin.write(self._preamble)
                    self._preamble = None
                await self._process.stdin.drain()
            except (Exception, asyncio.CancelledError):
                await self._stop()
                raise
        return self

    async def __aexit__(self, *_):
        await self.close()

    async def call(self, method: str, params: dict | None = None, *, notify=None):
        async with self._lock:
            try:
                timeout = self.timeout
                if method == "initialize" and self._request_id == 0 and self._initialize_timeout is not None:
                    timeout = self._initialize_timeout
                return await asyncio.wait_for(self._exchange(method, params, notify=notify), timeout)
            except DshRpcError:
                raise
            except (Exception, asyncio.CancelledError):
                await self._stop()
                raise

    async def _exchange(self, method, params, *, notify=None):
        process = self._process
        if process is None or process.returncode is not None:
            raise DshProtocolError("DSH process is unavailable")
        self._request_id += 1
        request_id = self._request_id
        request = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            request["params"] = params
        self._send(process, request)
        await process.stdin.drain()
        while True:
            line = await process.stdout.readline()
            if not line:
                raise DshProtocolError("DSH closed stdout before responding")
            try:
                frame = json.loads(line)
            except ValueError:
                raise DshProtocolError("DSH emitted invalid JSON-RPC") from None
            if not isinstance(frame, dict) or frame.get("jsonrpc") != "2.0":
                raise DshProtocolError("DSH emitted an invalid envelope")
            if "method" in frame:
                if "id" in frame:
                    response = {"jsonrpc": "2.0", "id": frame["id"]}
                    if self._reverse is None:
                        response["error"] = {"code": -32601, "message": "Reverse requests disabled"}
                    else:
                        response["result"] = await self._reverse(frame)
                    self._send(process, response)
                    await process.stdin.drain()
                elif notify is not None:
                    notify(frame)
                continue
            if type(frame.get("id")) is not int or frame["id"] != request_id:
                raise DshProtocolError("DSH response id does not match request")
            if "result" in frame and "error" not in frame:
                return frame["result"]
            error = frame.get("error")
            if "result" not in frame and isinstance(error, dict) and type(error.get("code")) is int:
                raise DshRpcError(error["code"])
            raise DshProtocolError("DSH response has no valid result or error")

    @staticmethod
    def _send(process, frame):
        process.stdin.write((json.dumps(frame, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"))

    async def shutdown(self):
        """Request SDK disposal and wait for exit, with forced cleanup as fallback."""
        async with self._lock:
            try:
                if self._shutdown_timeout is None:
                    await asyncio.wait_for(self._exchange("shutdown", None), self.timeout)
                    await asyncio.wait_for(self._drain_exit(), self.timeout)
                else:
                    async with asyncio.timeout(self._shutdown_timeout):
                        await self._exchange("shutdown", None)
                        await self._drain_exit()
            finally:
                await self._stop()

    async def close(self):
        async with self._lock:
            await self._stop()

    async def _stop(self):
        process = self._process
        if process is None:
            return
        cleanup = asyncio.create_task(self._terminate(process))
        interrupted = False
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                interrupted = True
        if cleanup.cancelled():
            raise ProcessCleanupUnconfirmed("DSH cleanup task was interrupted")
        cleanup.result()
        if interrupted:
            raise asyncio.CancelledError

    async def _terminate(self, process):
        try:
            process.stdin.close()
            try:
                if os.name == "posix":
                    os.killpg(process.pid, signal.SIGKILL)
                elif self._job is not None:
                    await asyncio.to_thread(self._job.terminate_and_wait)
                    self._job = None
                elif process.returncode is None:
                    process.kill()
            except ProcessLookupError:
                pass
            if self._linux_group is not None:
                await asyncio.to_thread(self._linux_group.close)
                self._linux_group = None
            await asyncio.wait_for(self._drain_exit(), timeout=5)
        except OSError as error:
            raise ProcessCleanupUnconfirmed("DSH process teardown could not be confirmed") from error
        self._process = None

    async def _drain_exit(self):
        process = self._process
        # Drain without retaining output so a full pipe cannot delay process reaping.
        while await process.stdout.read(64 * 1024):
            pass
        await process.wait()
