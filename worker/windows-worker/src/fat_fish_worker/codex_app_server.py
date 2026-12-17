"""Persistent, windowless Codex App Server transport."""

import asyncio
from contextlib import asynccontextmanager
import json
import logging
from pathlib import Path

from .engines import EngineError, EngineResult, task_key
from .policy import WorkError


def _visible(text, limit):
    return " ".join("".join(char if char.isprintable() else " " for char in text).split())[:limit] \
        if isinstance(text, str) else ""


def _rpc_failure(method, params, error, fallback):
    if not isinstance(error, dict) or error.get("code") != -32600:
        return fallback
    thread = params.get("threadId")
    if not isinstance(thread, str) or not isinstance(error.get("message"), str):
        return fallback
    message = error["message"].casefold()
    if method == "thread/resume" and message == f"thread {thread} already has an active writer":
        return "native_session_in_use"
    if method in {"thread/read", "thread/turns/list", "thread/resume"} and message in {
        f"thread not found: {thread}", f"thread {thread} not found", f"no rollout found for thread id {thread}",
    }:
        return "native_session_missing"
    return fallback


class AppServer:
    retry_delays = (2, 3, 5)

    def check_lease(self):
        authorized = getattr(self.context, "authorized", None)
        if authorized and not authorized():
            raise EngineError("permission_denied")

    async def restore(self, resume, policy):
        for attempt, delay in enumerate((0, *self.retry_delays)):
            if delay:
                await asyncio.sleep(delay)
            self.check_lease()
            try:
                return await self.call("thread/resume", {"threadId": resume, "excludeTurns": True, **policy},
                                       "native_session_resume_failed")
            except EngineError as exc:
                if exc.code != "native_session_in_use" or attempt == len(self.retry_delays):
                    raise

    def __init__(self, process, context=None, workspace=None, edit=False, review=True):
        self.process, self.context = process, context
        self.workspace, self.edit, self.review = workspace, edit, review
        self.sequence = 0
        self.thread = self.turn = None
        self.text = []
        self.finished = None
        self.questions = 0
        self.question_items = set()
        self.pending_questions = []

    async def send(self, value):
        self.process.stdin.write(json.dumps(value, ensure_ascii=False).encode() + b"\n")
        await self.process.stdin.drain()

    async def frame(self):
        line = await self.process.stdout.readline()
        if not line or len(line) > 4 * 1024 * 1024:
            raise EngineError("invalid_engine_event")
        try:
            result = json.loads(line)
        except ValueError:
            raise EngineError("invalid_engine_event") from None
        if not isinstance(result, dict):
            raise EngineError("invalid_engine_event")
        return result

    async def call(self, method, params, error="agent_execution_failed"):
        log = logging.getLogger(__name__)
        try:
            result = await self._request(method, params, error)
        except BaseException as exc:
            log.info("Codex RPC %s %s", method, getattr(exc, "code", type(exc).__name__))
            raise
        log.info("Codex RPC %s ok", method)
        return result

    async def _request(self, method, params, error):
        self.sequence += 1
        ident = self.sequence
        await self.send({"id": ident, "method": method, "params": params})
        while True:
            frame = await self.frame()
            if frame.get("id") == ident and "method" not in frame:
                if "error" in frame or not isinstance(frame.get("result"), dict):
                    raise EngineError(_rpc_failure(method, params, frame.get("error"), error))
                return frame["result"]
            await self.observe(frame)

    async def observe(self, frame):
        method, params = frame.get("method"), frame.get("params")
        if not isinstance(params, dict):
            return
        if "id" in frame:
            await self.respond(frame["id"], method, params)
            return
        if not self.thread or params.get("threadId") != self.thread:
            return
        current = params.get("turn")
        if method in ("turn/started", "turn/completed") and isinstance(current, dict):
            if not self.turn and method == "turn/started" and isinstance(current.get("id"), str):
                self.turn = current["id"]
            if current.get("id") == self.turn and method == "turn/completed":
                self.finished = current.get("status") or "failed"
        if not self.turn or params.get("turnId") != self.turn or method != "item/completed":
            return
        item = params.get("item")
        if not isinstance(item, dict):
            return
        kind = item.get("type")
        if kind == "agentMessage" and item.get("questions"):
            key = item.get("id")
            if (isinstance(key, str) and key and key not in self.question_items
                    and len(self.question_items) < 3 and self.finished is None):
                self.question_items.add(key)
                self.pending_questions.append(item["questions"])
            return
        if kind == "agentMessage" and isinstance(item.get("text"), str) and item["text"].strip():
            if len(self.text) < 32:
                self.text.append(item["text"][:16_000])
        elif kind in {"commandExecution", "fileChange", "mcpToolCall"}:
            await self.context.progress({"engine": "codex", "stage": kind, "state": "finished"})

    async def answer_async_questions(self, rows):
        if not self.context.live() or not isinstance(rows, list) or not 1 <= len(rows) <= 3:
            return
        questions = []
        for index, row in enumerate(rows):
            if not isinstance(row, dict) or row.get("isSecret"):
                return
            options = row.get("options")
            if options is None:
                options = []
            if not isinstance(options, list) or len(options) > 5:
                return
            questions.append({"id": str(index), "question": row.get("title"),
                              "options": [{"label": label} for label in options]})
        answers = await self.ask(questions)
        if not answers or not self.context.live() or self.finished is not None:
            return
        self.check_lease()
        lines = [f"{_visible(questions[int(key)]['question'], 450)}：{value['answers'][0]}"
                 for key, value in answers.items() if value["answers"]]
        if lines:
            response = await self.call("turn/steer", {
                "threadId": self.thread, "expectedTurnId": self.turn,
                "input": [{"type": "text", "text": "\n".join(lines), "text_elements": []}],
            })
            if response.get("turnId") != self.turn:
                raise EngineError("invalid_engine_event")

    async def ask(self, questions):
        if (not isinstance(questions, list) or not 1 <= len(questions) <= 3 - self.questions
                or any(not isinstance(row, dict) or row.get("isSecret") is True for row in questions)):
            return {}
        answers = {}
        for row in questions:
            key = row.get("id")
            prompt = _visible(row.get("question"), 450)
            if not isinstance(key, str) or not 1 <= len(key) <= 80 or not prompt or key in answers:
                return {}
            options = row.get("options") or []
            if not isinstance(options, list) or len(options) > 5:
                return {}
            labels = [_visible(value.get("label"), 90) if isinstance(value, dict) else "" for value in options]
            if any(not label for label in labels):
                return {}
            if labels:
                prompt += "\n" + "\n".join(f"{i}. {label}" for i, label in enumerate(labels, 1))
            self.questions += 1
            answer = await self.context.request("waiting_input", {"prompt": "Codex 需要补充信息。\n" + prompt})
            if not isinstance(answer, str):
                return {}
            choice = answer.strip()
            if choice.isascii() and choice.isdecimal() and 1 <= int(choice) <= len(labels):
                choice = options[int(choice) - 1]["label"]
            answers[key] = {"answers": [choice]} if choice else {"answers": []}
        return answers

    async def respond(self, ident, method, params):
        own = (self.thread is not None and self.turn is not None and params.get("threadId") == self.thread
               and params.get("turnId") == self.turn and self.context.live())
        result = None
        try:
            if method == "item/tool/requestUserInput":
                result = {"answers": await self.ask(params.get("questions")) if own else {}}
            elif method == "item/fileChange/requestApproval":
                grant = params.get("grantRoot")
                allowed = (own and self.edit and isinstance(grant, str) and Path(grant).is_absolute()
                           and Path(grant).resolve(strict=True) == self.workspace)
                if allowed and self.review:
                    allowed = await self.context.request("waiting_approval", {
                        "prompt": "允许 Codex 在本次隔离副本中执行它申请的文件变更吗？",
                        "action": {"engine": "codex", "operation": "isolated_file_change"},
                    }) is True
                result = {"decision": "accept" if allowed and self.context.live() else "decline"}
            elif method in {"item/commandExecution/requestApproval", "item/permissions/requestApproval"}:
                result = {"permissions": {}, "scope": "turn"} if "permissions" in method else {"decision": "decline"}
        except (WorkError, OSError, ValueError):
            if method == "item/tool/requestUserInput":
                result = {"answers": {}}
            elif method == "item/fileChange/requestApproval":
                result = {"decision": "decline"}
        await self.send({"id": ident, "result": result} if result is not None else {
            "id": ident, "error": {"code": -32601, "message": "Unsupported request"},
        })

    async def models(self):
        options, cursor = [], None
        for _ in range(6):
            result = await self.call("model/list", {"includeHidden": False, "limit": 40,
                                                   **({"cursor": cursor} if cursor else {})}, "engine_unavailable")
            rows = result.get("data")
            if not isinstance(rows, list):
                raise EngineError("invalid_engine_event")
            for row in rows:
                if not isinstance(row, dict) or row.get("hidden") is True or not _visible(row.get("model"), 120):
                    continue
                efforts = [item["reasoningEffort"] for item in row.get("supportedReasoningEfforts", [])
                           if isinstance(item, dict) and isinstance(item.get("reasoningEffort"), str)]
                options.append({"engine": "codex", "model": row["model"], "efforts": efforts,
                                "default_effort": row.get("defaultReasoningEffort"),
                                "is_default": row.get("isDefault") is True})
            cursor = result.get("nextCursor")
            if not isinstance(cursor, str) or not cursor:
                return options
        raise EngineError("invalid_engine_event")

    async def run(self, goal, model, effort, *, workspace_id, resume, persistent):
        approval = "on-request" if self.edit and self.review else "never"
        policy = {"cwd": str(self.workspace), "model": model, "approvalPolicy": approval,
                  "sandbox": "workspace-write" if self.edit else "read-only"}
        if resume:
            known = await self.call("thread/read", {"threadId": resume, "includeTurns": False},
                                    "native_session_read_failed")
            if known.get("thread", {}).get("status", {}).get("type") == "active":
                raise EngineError("native_session_busy")
            tail = await self.call("thread/turns/list", {"threadId": resume, "limit": 1},
                                   "native_session_history_failed")
            turns = tail.get("data")
            if not isinstance(turns, list):
                raise EngineError("invalid_engine_event")
            if turns and turns[0].get("status") == "inProgress":
                raise EngineError("native_session_busy")
            response = await self.restore(resume, policy)
        else:
            response = await self.call("thread/start", {"ephemeral": not persistent, **policy})
        from .codex import desktop_url
        self.thread = response.get("thread", {}).get("id")
        desktop_url(self.thread)
        if resume and self.thread != resume:
            raise EngineError("invalid_engine_event")
        if persistent and callable(getattr(self.context, "bind_native", None)):
            self.context.bind_native("codex", self.thread, workspace_id, model, effort)
        await self.context.progress({"engine": "codex", "stage": "native_session_started", "model": model, "effort": effort})
        sandbox = {"type": "readOnly", "networkAccess": False}
        if self.edit:
            sandbox = {"type": "workspaceWrite", "networkAccess": False, "writableRoots": [str(self.workspace)],
                       "excludeTmpdirEnvVar": True, "excludeSlashTmp": True}
        try:
            self.check_lease()
            response = await self.call("turn/start", {
                "threadId": self.thread, "clientUserMessageId": task_key(self.context), "cwd": str(self.workspace),
                "model": model, "effort": effort, "approvalPolicy": approval, "sandboxPolicy": sandbox,
                "input": [{"type": "text", "text": goal, "text_elements": []}],
            })
            ident = response.get("turn", {}).get("id")
            if not isinstance(ident, str) or self.turn not in (None, ident):
                raise EngineError("invalid_engine_event")
            self.turn = ident
            while self.finished is None:
                # Never nest a steer RPC inside another RPC's response loop.
                if self.pending_questions:
                    await self.answer_async_questions(self.pending_questions.pop(0))
                else:
                    await self.observe(await self.frame())
        except asyncio.CancelledError:
            if self.turn and self.finished is None:
                try:
                    await asyncio.wait_for(self.call("turn/interrupt", {"threadId": self.thread, "turnId": self.turn}), 2)
                except (EngineError, TimeoutError, OSError):
                    pass
            raise
        logging.getLogger(__name__).info("Codex turn completed=%s", self.finished == "completed")
        if self.finished != "completed" or not self.text:
            raise EngineError("agent_execution_failed")
        return EngineResult(self.text[-1], self.thread, can_continue=persistent, model=model, effort=effort)


@asynccontextmanager
async def open_server(binary, workspace, env, context=None, *, edit=False, review=True, process_factory=None):
    if process_factory is None:
        from .scripts import process_stream
        process_factory = process_stream
    # Worker tasks cannot wait for interactive Windows sandbox installation.
    argv = [str(binary), "-c", 'windows.sandbox="unelevated"']
    if edit:
        argv.extend(["-c", "mcp_servers={}",
                     "-c", "sandbox_workspace_write.network_access=false"])
    argv.extend(["app-server", "--listen", "stdio://"])
    async with process_factory(argv, cwd=workspace, env=env) as process:
        async def drain():
            while process.stderr is not None and await process.stderr.read(16384):
                pass

        errors = asyncio.create_task(drain())
        try:
            server = AppServer(process, context, workspace, edit, review)
            await server.call("initialize", {
                "clientInfo": {"name": "fat_fish_windows_worker", "version": "0.1.0"},
                "capabilities": {"experimentalApi": True},
            })
            await server.send({"method": "initialized"})
            yield server
        finally:
            errors.cancel()
            await asyncio.gather(errors, return_exceptions=True)
