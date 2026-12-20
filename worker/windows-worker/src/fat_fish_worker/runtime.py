"""Worker-side authorization, dispatch, execution lifetimes and receipts."""

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
from uuid import uuid4

from .artifacts import Artifacts, MAX_FILE, valid_id
from . import device, effects, features, files, scripts
from .document_text import delivery_evidence
from .local_status import set_control_session
from .policy import WorkError, authorize, positive_int, reparse
from .store import Store, TERMINAL


class Context:
    def __init__(self, runtime, task, lease, action, params, grant_id, revision, role):
        self.runtime, self.task_id, self.lease = runtime, task, lease
        self.action, self.params = action, params
        self.state = runtime.state
        self.revoked = False
        self.expired = False
        self.started = False
        self.grant_id = grant_id
        self.revision = revision
        self.role = role
        self.pending = None

    def feature_available(self, key):
        return key in self.runtime.enabled_features()

    def authorized(self):
        return not self.revoked and time.monotonic() < self.lease

    def live(self):
        return self.runtime.connected and self.authorized()

    async def progress(self, data):
        if self.authorized() and self.pending is None:
            await self.runtime.emit(self.task_id, "running", progress=data)

    async def publish(self, path, filename=None):
        if not self.authorized():
            raise WorkError("permission_denied")
        return await asyncio.to_thread(self.runtime.artifacts.publish, Path(path), filename)

    def bind_native(self, engine, session_id, workspace_id, model, effort):
        self.runtime.store.native(self.task_id, engine, session_id, True,
                                  workspace_id=workspace_id, model=model, effort=effort)

    def native_session(self, task_id):
        return self.runtime.store.native_session(task_id)

    async def request(self, state, payload):
        if state not in {"waiting_input", "waiting_approval"} or self.pending or not self.live():
            raise WorkError("permission_denied")
        if (not isinstance(payload, dict) or not isinstance(payload.get("prompt"), str)
                or not 1 <= len(payload["prompt"]) <= 1200):
            raise WorkError("invalid_argument")
        if self.action == "project.lookup" and not self.feature_available("project.remember"):
            payload = {**payload, "prompt": payload["prompt"].replace("回复「1 记住」可同时记住项目。", "")}
            if "choices" in payload:
                payload["choices"] = [name for name in payload["choices"] if name != "remember_project"]
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        if len(body.encode()) > 8192:
            raise WorkError("invalid_argument")
        request_id = str(uuid4())
        expires = 90 if state == "waiting_approval" else 300
        digest = hashlib.sha256(f"{self.task_id}:{request_id}:{body}".encode()).hexdigest()
        future = asyncio.get_running_loop().create_future()
        self.script_choices = payload.get("choices", ()) if self.action == "project.lookup" else ()
        self.pending = (state, request_id, digest, time.monotonic() + expires, future)
        try:
            await self.runtime.emit(self.task_id, state, result={
                **payload, "request_id": request_id, "digest": digest,
                "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=expires)).isoformat(),
            })
            answer = await asyncio.wait_for(future, expires)
            if not self.live():
                raise WorkError("permission_denied")
            if (self.action == "project.lookup" and isinstance(answer, str)
                    and (answer == "remember_project" or answer.strip().endswith("记住"))
                    and not self.feature_available("project.remember")):
                raise WorkError("permission_denied")
            await self.runtime.emit(self.task_id, "running")
            return answer
        except TimeoutError as exc:
            raise WorkError("request_expired") from exc
        finally:
            self.pending = None

    def reply(self, packet):
        if not self.live() or self.pending is None:
            raise WorkError("no_pending_request")
        state, request_id, digest, expires, future = self.pending
        if packet.get("request_id") != request_id or future.done() or time.monotonic() >= expires:
            raise WorkError("request_changed")
        if state == "waiting_approval":
            if (packet["type"] != "task.approval" or packet.get("digest") != digest
                    or type(packet.get("approved")) is not bool):
                raise WorkError("request_changed")
            answer = packet["approved"]
            if "preference" in packet:
                if not answer or packet["preference"] not in self.script_choices:
                    raise WorkError("request_changed")
                answer = packet["preference"]
        else:
            answer = packet.get("answer")
            if packet["type"] != "task.answer" or not isinstance(answer, str) or not 0 < len(answer) <= 4096:
                raise WorkError("invalid_argument")
        future.set_result(answer)


class Runtime:
    def __init__(self, config, state):
        self.config, self.state = dict(config), state
        self.config["roots"] = {}
        for alias, name in config.get("roots", {}).items():
            path = Path(name)
            try:
                if path.is_absolute() and path.is_dir() and not reparse(path):
                    self.config["roots"][alias] = str(path.resolve(strict=True))
            except OSError:
                continue
        state.mkdir(parents=True, exist_ok=True)
        self.store = Store(state / "worker.sqlite3")
        self.artifacts = Artifacts(state / "artifacts")
        self.jobs = {}
        self.contexts = {}
        self.inbound = {}
        self.send = None
        self.connected = False
        self.paused = features.snapshot(self.config, state)["paused"]
        self.control_session = str(uuid4())
        self.normal = asyncio.Semaphore(2)
        self.heavy = asyncio.Semaphore(1)
        self.desktop = asyncio.Lock()
        self.overlay = effects.Overlay(self.desktop)
        self.engines = None
        try:
            from .engines import load_engines
        except ModuleNotFoundError as exc:
            if exc.name != __package__ + ".engines":
                raise
        else:
            self.engines = load_engines(config, state)

    def capabilities(self):
        capabilities = ["device.status", "file.list", "file.find", "file.stat", "file.get", "file.put", "script.run",
                        "project.lookup"]
        if os.name == "nt":
            capabilities += ["screen.list", "screen.capture", "effect.play"]
        if self.engines:
            capabilities += self.engines.capabilities()
        git_path = self.config.get("git")
        if (isinstance(git_path, str) and Path(git_path).is_absolute()
                and Path(git_path).is_file() and self.config.get("workspaces")):
            capabilities.append("workspace.apply")
        return sorted(set(capabilities) & self.enabled_features())

    def enabled_features(self):
        return features.enabled_keys(features.snapshot(self.config, self.state))

    def check_feature(self, action, params):
        if not features.allowed(self.enabled_features(), action, params):
            raise WorkError("capability_unavailable")

    async def notify(self, name, **fields):
        if self.send is None:
            return
        try:
            await self.send(name, **fields)
        except (ConnectionError, RuntimeError, OSError):
            return

    async def emit(self, task, state, **fields):
        value = self.store.event(task, state, **fields)
        await self.notify("task.event", **value)
        return value

    async def submit(self, msg):
        task = valid_id(msg["task_id"])
        auth, params, action = msg["authorization"], msg.get("params", {}), msg["action"]
        if not isinstance(auth, dict) or not isinstance(params, dict):
            raise WorkError("invalid_argument")
        grant_id, revision = auth.get("grant_id"), auth.get("policy_revision")
        if not isinstance(grant_id, str) or not grant_id or type(revision) is not int or revision < 0:
            raise WorkError("invalid_argument")
        if action not in self.capabilities():
            raise WorkError("capability_unavailable")
        self.check_feature(action, params)
        authorize(self.config, action, params, auth.get("role"))
        limits = msg.get("limits", {})
        if not isinstance(limits, dict):
            raise WorkError("invalid_argument")
        lease = positive_int(auth.get("lease_seconds"), 120)
        timeout = positive_int(limits.get("timeout_seconds"), 3600)
        output = positive_int(limits.get("output_bytes"), MAX_FILE)
        try:
            due = datetime.fromisoformat(msg["submit_by"].replace("Z", "+00:00"))
            if due <= datetime.now(timezone.utc):
                raise WorkError("expired")
        except (TypeError, AttributeError, ValueError) as exc:
            raise WorkError("invalid_argument") from exc
        stable = {key: msg[key] for key in ("action", "params", "authorization", "limits", "submit_by")}
        digest = hashlib.sha256(json.dumps(stable, ensure_ascii=False, sort_keys=True,
                                           separators=(",", ":")).encode()).hexdigest()
        if len(self.jobs) >= 16 and not self.store.events(task, 0):
            raise WorkError("queue_full")
        if self.paused and not self.store.events(task, 0):
            raise WorkError("worker_paused")
        record = self.store.admit(task, digest)
        if record == "conflict":
            raise WorkError("submission_conflict")
        await self.notify("task.accepted", task_id=task, reply_to=msg["message_id"])
        if record == "duplicate":
            await self.query(task, 0)
            return
        context = Context(self, task, time.monotonic() + lease, action, params, grant_id, revision, auth["role"])
        self.contexts[task] = context
        self.jobs[task] = asyncio.create_task(self._execute(context, timeout, output))

    async def query(self, task, after):
        valid_id(task)
        if type(after) is not int or after < 0:
            raise WorkError("invalid_argument")
        for event in self.store.events(task, after):
            await self.notify("task.event", **event)

    def stop(self, task, *, expired=False, grant_id=None):
        if task in self.jobs:
            context = self.contexts[task]
            if context.revoked or (grant_id is not None and context.grant_id != grant_id):
                return
            context.revoked = True
            context.expired = expired
            if context.started:
                self.jobs[task].cancel()

    def renew(self, task, lease, grant_id, revision):
        context = self.contexts.get(task)
        if (context and context.authorized() and context.grant_id == grant_id
                and type(revision) is int and revision >= context.revision):
            context.lease = time.monotonic() + positive_int(lease, 120)
            context.revision = revision

    def local_control(self):
        folder = self.state / "local-control"
        ready = []
        for command in folder.glob("*.json"):
            try:
                valid_id(command.stem)
                if command.stat().st_size > 4096 or command.is_symlink():
                    continue
                data = json.loads(command.read_text(encoding="utf-8-sig"))
                if data.get("session") == self.control_session and type(data.get("issued")) is int:
                    ready.append((data["issued"], command.name, data))
            except (OSError, ValueError, WorkError, AttributeError):
                pass
            finally:
                try:
                    command.unlink(missing_ok=True)
                except OSError:
                    pass
        for _, _, data in sorted(ready):
            action = data.get("action")
            if action == "shutdown":
                self.paused = True
                for task in tuple(self.jobs):
                    self.stop(task)
                return False
            if action in ("pause", "resume"):
                self.paused = action == "pause"
                features.pause(self.state, self.paused)
                if self.paused:
                    for task, context in self.contexts.items():
                        if context.action == "agent.run" and context.params.get("computer_use") is True:
                            self.stop(task)
            elif action == "stop":
                try:
                    self.stop(valid_id(data.get("task_id")))
                except WorkError:
                    continue
        return True

    async def watch(self):
        set_control_session(self.state, self.control_session)
        try:
            while self.local_control():
                enabled = self.enabled_features()
                for task, context in list(self.contexts.items()):
                    if not features.allowed(enabled, context.action, context.params):
                        self.stop(task)
                    elif not context.authorized() and not context.revoked:
                        self.stop(task, expired=True)
                await asyncio.sleep(.25)
        finally:
            set_control_session(self.state, None)

    async def close(self):
        tasks = list(self.jobs.values())
        for task in list(self.jobs):
            self.stop(task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.overlay.close()
        self.store.close()

    async def _thread(self, function, *args, commits=False, **kwargs):
        """Do not publish a terminal cancellation until desktop/file work has stopped."""
        job = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
        try:
            return await asyncio.shield(job)
        except asyncio.CancelledError:
            result, = await asyncio.gather(job, return_exceptions=True)
            if commits and not isinstance(result, BaseException):
                raise WorkError("outcome_unknown") from None
            raise

    async def _execute(self, ctx, timeout, output):
        task_id, action = ctx.task_id, ctx.action
        runs_script = action == "project.lookup" and ctx.params.get("operation") == "run"
        semaphore = self.heavy if runs_script or action in {"script.run", "agent.run", "workspace.apply"} else self.normal
        try:
            ctx.started = True
            async with asyncio.timeout(timeout), semaphore:
                if not ctx.authorized():
                    if ctx.revoked and not ctx.expired:
                        raise asyncio.CancelledError
                    raise WorkError("expired")
                await self.emit(task_id, "running")
                result = await self._run(ctx, output)
                if action == "file.get" or action == "project.lookup" and ctx.params.get("operation") == "get":
                    if artifact := result.get("artifact"):
                        result.update(await self._thread(delivery_evidence, self.artifacts, artifact))
                if not ctx.authorized():
                    if action in {"file.put", "workspace.apply"}:
                        raise WorkError("outcome_unknown")
                    raise WorkError("expired")
                native = result.pop("native_session_id", None)
                if native:
                    self.store.native(task_id, result.get("engine"), native, result.get("can_continue") is True)
                if additions := result.pop("artifacts", []):
                    result.setdefault("artifact", additions[0])
                if action in {"script.run", "project.lookup"} and result.get("returncode", 0) != 0:
                    await self.emit(task_id, "failed", result=result, code="script_failed")
                else:
                    await self.emit(task_id, "succeeded", result=result)
        except asyncio.CancelledError:
            await self.emit(task_id, "expired" if ctx.expired else "cancelled")
        except TimeoutError:
            await self.emit(task_id, "failed", code="execution_timeout")
        except WorkError as exc:
            state = exc.code if exc.code in {"outcome_unknown", "expired"} else "failed"
            await self.emit(task_id, state, code=exc.code)
        except FileNotFoundError:
            await self.emit(task_id, "failed", code="target_missing")
        except (KeyError, TypeError, ValueError):
            await self.emit(task_id, "failed", code="invalid_argument")
        except Exception as exc:
            from .engines import EngineError
            code = exc.code if isinstance(exc, EngineError) else "execution_error"
            await self.emit(task_id, "outcome_unknown" if code == "outcome_unknown" else "failed", code=code)
        finally:
            self.jobs.pop(task_id, None)
            self.contexts.pop(task_id, None)
            self.inbound.pop(task_id, None)
            self.artifacts.release(task_id)

    async def _run(self, ctx, output):
        action, params, config = ctx.action, ctx.params, self.config
        self.check_feature(action, params)
        if self.paused:
            raise WorkError("worker_paused")
        if action == "device.status":
            status = await self._thread(device.host_status, self.state)
            status["monitors"] = list(await self._thread(device.monitors)) if status["desktop_ready"] else []
            return status
        if action == "screen.list":
            displays = await self._thread(device.monitors)
            return {"targets": ["primary", "desktop", *displays, *config.get("windows", {})]}
        if action == "screen.capture":
            target = params.get("target", "primary")
            if isinstance(target, str) and (ctx.role == "global_admin" or (
                    target not in {"primary", "desktop"} and not target.startswith("display:"))):
                from .window_capture import capture
                return await capture(config, params, self.artifacts, ctx.role != "owner", ctx.live,
                                     request_input=ctx.request)
            return await self._thread(device.capture, config, params, self.artifacts,
                                      shared_only=ctx.role == "global_admin")
        if action == "effect.play":
            if params.get("buttons"):
                return await self.overlay.play(config, params, started=lambda result: self.emit(
                    ctx.task_id, "running", result=result))
            return await self.overlay.play(config, params)
        if action in {"file.list", "file.find"}:
            return await self._thread(files.find, config, params, recursive=action == "file.find")
        if action == "file.stat":
            return await self._thread(files.inspect, config, params, ctx.live)
        if action == "file.get":
            artifact = await self._thread(files.get, config, params, self.artifacts)
            return {"artifact": artifact}
        if action == "file.put":
            expected = valid_id(params.get("artifact_id"))
            event = self.inbound.setdefault(ctx.task_id, asyncio.Event())
            await event.wait()
            if not ctx.live():
                raise WorkError("permission_denied")
            return await self._thread(files.put, config, params, self.artifacts.path(expected), ctx.live, commits=True)
        if action == "script.run":
            return await self.run_project_script(config, params, ctx, output)
        if action == "project.lookup":
            from .project_search import lookup
            if config.get("project_search", {}).get("semantic_search") and not {
                "agent.run", "agent.dsh"
            } <= self.enabled_features():
                # Local file matching remains available when model assistance is off.
                from copy import copy
                limited = copy(self)
                limited.config = {**config, "project_search": {**config["project_search"], "semantic_search": False}}
                return await lookup(limited, ctx, output)
            return await lookup(self, ctx, output)
        if action == "agent.models" and self.engines:
            return await self.engines.models(params, ctx)
        if action == "agent.run" and self.engines:
            if params.get("computer_use") is True:
                async with self.desktop:
                    if not ctx.live():
                        raise WorkError("permission_denied")
                    return await self.engines.run(params, ctx)
            return await self.engines.run(params, ctx)
        if action == "workspace.apply":
            from .workspaces import apply
            return await apply(config, params, ctx)
        raise WorkError("capability_unavailable")

    async def run_project_script(self, config, params, ctx, output):
        self.check_feature(ctx.action, ctx.params)
        raw = await scripts.run_script(config, params, min(output, 8 * 1024 * 1024))
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "script-output.txt"
            log.write_text(raw.pop("stdout") + "\n--- stderr ---\n" + raw.pop("stderr"), encoding="utf-8")
            raw["artifact"] = await ctx.publish(log)
        return raw
