"""Desktop sessions belong to the installed app, not the Worker process."""

import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
import re
import stat
from uuid import uuid4
from weakref import WeakKeyDictionary

import aiohttp

from .engines import EngineError, EngineResult, process_environment, registered_path, task_key, verified_installation
from .files import _safe_read, locked_parent
from .policy import WorkError


def read_desktop_token(config):
    if "token_file" not in config:
        token = os.environ.get("FFA_WORK_DSH_DESKTOP_TOKEN", "")
        if len(token) >= 32:
            return token
        raise EngineError("native_app_unavailable")

    value = config["token_file"]
    if not isinstance(value, str) or not 1 <= len(value) <= 1024 or "\x00" in value:
        raise EngineError("native_app_unavailable")
    path = Path(value)
    if not path.is_absolute() or (os.name == "nt" and not re.fullmatch(r"[A-Za-z]:", path.drive)):
        raise EngineError("native_app_unavailable")
    try:
        if os.path.normcase(str(path.resolve(strict=True))) != os.path.normcase(str(path)):
            raise EngineError("native_app_unavailable")
        with locked_parent(path.parent, path), _safe_read(path) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 43 <= info.st_size <= 130:
                raise EngineError("native_app_unavailable")
            data = stream.read(131)
    except (OSError, WorkError, RuntimeError):
        raise EngineError("native_app_unavailable") from None
    match = re.fullmatch(rb"([A-Za-z0-9_-]{43,128})(?:\r?\n)?", data)
    if not match:
        raise EngineError("native_app_unavailable")
    return match[1].decode("ascii")


def desktop_settings(options):
    desktop = options.get("desktop")
    if not isinstance(desktop, dict) or desktop.get("app_verified") is not True:
        raise EngineError("native_app_unavailable")
    port = desktop.get("port")
    if type(port) is not int or not 1024 <= port <= 65535:
        raise EngineError("native_app_unavailable")
    return desktop, port


@asynccontextmanager
async def desktop_host(options, state):
    desktop, port = desktop_settings(options)
    if desktop.get("start_when_closed") is not True:
        yield
        return
    token = await asyncio.to_thread(read_desktop_token, desktop)
    timeout = aiohttp.ClientTimeout(total=3)
    url = f"http://127.0.0.1:{port}/v1/status"
    async with aiohttp.ClientSession(timeout=timeout, headers={"Authorization": "Bearer " + token},
                                    trust_env=False) as client:
        async def online():
            try:
                async with client.post(url, json={"task_id": str(uuid4())}, allow_redirects=False) as reply:
                    if reply.status != 409:
                        raise EngineError("native_app_unavailable")
                    return True
            except (aiohttp.ClientConnectorError, aiohttp.ServerDisconnectedError, TimeoutError):
                return False
            except aiohttp.ClientError:
                raise EngineError("native_app_unavailable") from None

        if await online():
            yield
            return
        if os.name != "nt":
            raise EngineError("native_app_unavailable")
        async with _startup_lock():
            if not await online():
                await _ensure_desktop(options, desktop, state, token, online)
        yield


_startup_locks = WeakKeyDictionary()


def _startup_lock():
    return _startup_locks.setdefault(asyncio.get_running_loop(), asyncio.Lock())


async def _ensure_desktop(options, desktop, state, token, online):
    from .scripts import run_process

    binary, _ = await asyncio.to_thread(verified_installation, options, archive=True)
    home = registered_path(desktop.get("home"), directory=True)
    registered_path(str(home / "profiles" / "desktop"), directory=True)
    tasklist = Path(os.environ["SYSTEMROOT"]) / "System32" / "tasklist.exe"
    listed = await run_process([str(tasklist), "/FI", "IMAGENAME eq " + binary.name, "/FO", "CSV", "/NH"],
                               cwd=state, output_bytes=32_768)
    if listed["returncode"]:
        raise EngineError("native_app_unavailable")
    if binary.name.lower().encode() not in listed["stdout"].lower() and not await online():
        env = process_environment()
        env.update(DSH_HOME=str(home), DSH_TELEMETRY_MODE="DISABLED")
        if desktop.get("token_file") is None:
            env["FFA_WORK_DSH_DESKTOP_TOKEN"] = token
        try:
            await asyncio.to_thread(_launch_desktop, binary, env)
        except OSError:
            raise EngineError("native_app_unavailable") from None

    deadline = asyncio.get_running_loop().time() + 60
    while asyncio.get_running_loop().time() < deadline:
        if await online():
            return
        await asyncio.sleep(0.5)
    raise EngineError("native_app_unavailable")


def _launch_desktop(binary, env):
    # Start the verified GUI normally. Its lifetime is independent of this task.
    import subprocess
    import threading
    process = subprocess.Popen([str(binary)], cwd=binary.parent, env=env, close_fds=True,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    threading.Thread(target=process.wait, daemon=True).start()


async def run_desktop_dsh(options, workspace, goal, context, *, edit=None, cua=None, model=None, effort=None):
    desktop, port = desktop_settings(options)
    token = await asyncio.to_thread(read_desktop_token, desktop)
    task = task_key(context)
    root = f"http://127.0.0.1:{port}/v1/"
    client_timeout = aiohttp.ClientTimeout(total=5)
    async with aiohttp.ClientSession(
        timeout=client_timeout, headers={"Authorization": "Bearer " + token}, trust_env=False,
    ) as client:
        async def call(operation, body):
            async with client.post(root + operation, json=body, allow_redirects=False) as response:
                if response.status != 200:
                    raise EngineError("native_app_unavailable")
                payload = await response.json()
                if not isinstance(payload, dict):
                    raise EngineError("invalid_engine_event")
                return payload

        async def stop():
            try:
                answer = await call("cancel", {"task_id": task})
                for _ in range(12):
                    if answer.get("state") in ("cancelled", "failed", "succeeded"):
                        return
                    await asyncio.sleep(0.25)
                    answer = await call("status", {"task_id": task})
            except (EngineError, aiohttp.ClientError, TimeoutError):
                pass
            raise EngineError("outcome_unknown")

        async def observe(start=None):
            # A lost HTTP reply does not mean the desktop rejected the prompt.
            # Recover by task ID without replaying /start, /respond or /cancel.
            for attempt in range(3):
                if attempt:
                    await asyncio.sleep(0.25 * attempt)
                if not context.live() or not context.authorized():
                    if attempt or start is None:
                        await stop()
                    raise EngineError("permission_denied")
                try:
                    if start is not None and not attempt:
                        return await call("start", start)
                    return await call("status", {"task_id": task})
                except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, TimeoutError):
                    if attempt == 2:
                        raise

        async def interact(pending):
            request_id, kind, prompt = (pending.get(key) for key in ("id", "kind", "prompt"))
            if (not isinstance(request_id, str) or kind not in ("waiting_input", "waiting_approval")
                    or not isinstance(prompt, str) or not 1 <= len(prompt) <= 1200
                    or not callable(getattr(context, "request", None))):
                raise EngineError("engine_input_required")
            payload = {"prompt": prompt}
            if kind == "waiting_approval":
                payload["action"] = {"engine": "dsh", "operation": "isolated_file_change",
                                     "native_request": request_id}
            answer = asyncio.create_task(context.request(kind, payload))
            try:
                while True:
                    await asyncio.wait({answer}, timeout=0.4)
                    if not context.live():
                        raise EngineError("permission_denied")
                    if answer.done():
                        try:
                            decision = answer.result()
                        except WorkError:
                            decision = None
                        return await call("respond", {"task_id": task, "request_id": request_id,
                            **({"approved": decision is True} if kind == "waiting_approval" else
                               {"answer": decision if isinstance(decision, str) else ""})})
                    update = await observe()
                    current = update.get("pending")
                    if not isinstance(current, dict) or current.get("id") != request_id:
                        return update
            finally:
                answer.cancel()
                await asyncio.gather(answer, return_exceptions=True)

        sent = False
        expected = options.get("_resume") or ("ffa-work-" + task)
        bound = False
        try:
            sent = True
            request = {"task_id": task, "cwd": str(workspace), "goal": goal}
            if cua is not None:
                if edit is not None:
                    raise EngineError("permission_denied")
                request["cua"] = cua
            if edit is not None:
                request["edit"] = edit
            if options.get("_resume"):
                request["session_id"] = expected
            if model is not None:
                request.update(model=model, effort=effort)
            result = await observe(request)
            while True:
                if result.get("session_id") == expected and not bound:
                    if callable(getattr(context, "bind_native", None)):
                        context.bind_native("dsh", expected, options.get("_workspace_id"), model, effort)
                    await context.progress({"engine": "dsh", "stage": "native_session_started",
                                            **({"model": model, "effort": effort} if model else {})})
                    bound = True
                if result.get("state") not in ("starting", "running", "cancelling"):
                    break
                if not context.authorized() or not context.live():
                    await stop()
                    raise EngineError("permission_denied")
                if isinstance(result.get("pending"), dict):
                    result = await interact(result["pending"])
                    continue
                await asyncio.sleep(0.5)
                result = await observe()
            summary, ident = result.get("summary"), result.get("session_id")
            if result.get("state") == "waiting_input":
                await stop()
                raise EngineError("engine_input_required")
            if result.get("state") == "outcome_unknown":
                raise EngineError("outcome_unknown")
            if result.get("state") == "failed" and result.get("code") in {
                    "engine_credentials_missing", "engine_model_unavailable", "engine_effort_unavailable",
                    "native_session_missing", "native_session_busy"}:
                raise EngineError(result["code"])
            if (result.get("state") != "succeeded" or not isinstance(summary, str) or not summary.strip()
                    or ident != expected):
                raise EngineError("agent_execution_failed")
            return EngineResult(summary[:16_000], ident, can_continue=True, model=model, effort=effort)
        except asyncio.CancelledError:
            if sent:
                await stop()
            raise
        except (aiohttp.ClientError, TimeoutError):
            if sent:
                await stop()
            raise EngineError("native_app_unavailable") from None


async def desktop_models(options):
    desktop, port = desktop_settings(options)
    token = await asyncio.to_thread(read_desktop_token, desktop)
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5), trust_env=False,
                                        headers={"Authorization": "Bearer " + token}) as client:
            async with client.post(f"http://127.0.0.1:{port}/v1/models", json={}, allow_redirects=False) as response:
                if response.status != 200:
                    raise EngineError("native_app_unavailable")
                result = await response.json()
        valid = lambda value: isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", value)
        return [row for row in result.get("models", []) if isinstance(row, dict) and row.get("engine") == "dsh"
                and valid(row.get("model")) and isinstance(row.get("efforts"), list)
                and all(valid(effort) for effort in row["efforts"])]
    except (aiohttp.ClientError, TimeoutError, ValueError):
        raise EngineError("native_app_unavailable") from None
