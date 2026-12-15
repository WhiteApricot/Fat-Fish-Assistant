"""Fixed-version DeepSeek Harness SDK integration over JSON-RPC stdio."""

import asyncio
import base64
from contextlib import AsyncExitStack
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import unicodedata
from uuid import UUID
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .engines import EngineError, EngineResult, process_environment, task_key, verified_installation
from .policy import WorkError


_ENDPOINT = "https://api.deepseek.com/anthropic/v1/messages"
DEFAULT_MODEL = "deepseek-flash"
DEFAULT_EFFORT = "high"
_MODELS = {"deepseek-flash", "deepseek-v4-flash", "deepseek-v4-pro"}
_EFFORTS = ("off", "low", "high", "max")
_LIMIT = 128 * 1024
_QUESTION_TOOL = "ask_user_question"


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def _model_http(payload, key, *, timeout=24):
    body = json.dumps(payload, ensure_ascii=False).encode()
    request = Request(_ENDPOINT, data=body, headers={
        "Content-Type": "application/json", "x-api-key": key, "anthropic-version": "2023-06-01",
    })
    try:
        with build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=timeout) as reply:
            raw = reply.read(512 * 1024 + 1)
            content_type = "text/event-stream" if payload.get("stream") else "application/json"
            if (reply.status == 200 and reply.headers.get_content_type() == content_type
                    and len(raw) <= 512 * 1024):
                return 200, raw
    except HTTPError as error:
        error.close()
        return (error.code if 400 <= error.code <= 599 else 502), b"{}"
    except OSError:
        pass
    return 502, b"{}"


def _content(value, permitted=()):
    if isinstance(value, str):
        return value
    if not isinstance(value, list) or not 0 < len(value) <= 64:
        raise EngineError("invalid_model_request")
    blocks = []
    for block in value:
        if not isinstance(block, dict):
            raise EngineError("invalid_model_request")
        kind = block.get("type")
        if kind == "text" and isinstance(block.get("text"), str):
            blocks.append({"type": "text", "text": block["text"]})
        elif (kind == "thinking" and isinstance(block.get("thinking"), str)
              and ("signature" not in block or isinstance(block["signature"], str))):
            blocks.append({key: block[key] for key in ("type", "thinking", "signature") if key in block})
        elif kind == "redacted_thinking" and isinstance(block.get("data"), str):
            blocks.append({"type": kind, "data": block["data"]})
        elif (permitted and kind == "tool_use" and block.get("name") in permitted
              and isinstance(block.get("id"), str) and isinstance(block.get("input"), dict)):
            blocks.append({key: block[key] for key in ("type", "name", "id", "input")})
        elif permitted and kind == "tool_result" and isinstance(block.get("tool_use_id"), str):
            blocks.append({"type": kind, "tool_use_id": block["tool_use_id"],
                           "content": _content(block.get("content")), "is_error": block.get("is_error") is True})
        else:
            raise EngineError("invalid_model_request")
    return blocks


class ModelRelay:
    def __init__(self, key, model, context, send=_model_http, permitted=(), effort="off"):
        self.key = key
        self.model = model
        self.context = context
        self.send = send
        self.count = 0
        self.permitted = permitted
        self.effort = effort

    async def handle(self, frame):
        limit = 9 if self.permitted else 4
        if (frame.get("method") != "worker/model" or self.count >= limit
                or frame.get("id") != f"worker-model:{self.count + 1}" or not self.context.authorized()):
            raise EngineError("model_relay_denied")
        params = frame.get("params")
        raw = params.get("body") if isinstance(params, dict) else None
        if not isinstance(raw, str) or len(raw.encode()) > _LIMIT:
            raise EngineError("invalid_model_request")
        try:
            value = json.loads(raw)
        except ValueError:
            raise EngineError("invalid_model_request") from None
        if not isinstance(value, dict) or value.get("model") != self.model or value.get("stream") is not True:
            raise EngineError("invalid_model_request")
        tools = value.get("tools") or []
        if (not isinstance(tools, list) or len(tools) > len(self.permitted)
                or any(not isinstance(tool, dict) or tool.get("name") not in self.permitted
                       or not isinstance(tool.get("input_schema"), dict) for tool in tools)):
            raise EngineError("invalid_model_request")
        messages = value.get("messages")
        if not isinstance(messages, list) or not 0 < len(messages) <= 24:
            raise EngineError("invalid_model_request")
        mapped = []
        for item in messages:
            if not isinstance(item, dict) or item.get("role") not in ("user", "assistant"):
                raise EngineError("invalid_model_request")
            mapped.append({"role": item["role"], "content": _content(item.get("content"), self.permitted)})
        request = {"model": self.model, "messages": mapped, "stream": True,
                   "max_tokens": 4096, "thinking": {"type": "disabled" if self.effort == "off" else "enabled"}}
        if self.effort != "off":
            request["output_config"] = {"effort": self.effort}
        if "system" in value:
            request["system"] = _content(value["system"])
        if tools:
            request["tools"] = [{key: tool[key] for key in ("name", "description", "input_schema") if key in tool}
                                for tool in tools]
        self.count += 1
        status, body = await asyncio.to_thread(self.send, request, self.key)
        if not self.context.authorized():
            raise EngineError("permission_denied")
        if status == 401:
            raise EngineError("dsh_api_key_rejected")
        return {"status": status, "body": base64.b64encode(body).decode("ascii")}


class DshSession:
    def __init__(self, process, relay, task_id, context):
        self.process = process
        self.relay = relay
        self.session = "ffa-work-" + task_id
        self.context = context
        self.sequence = 0
        self.events = []
        self.questions_asked = 0

    async def _question(self, params):
        if (_QUESTION_TOOL not in self.relay.permitted or not isinstance(params, dict) or
                params.get("sessionId") != self.session or not self.context.live() or
                self.questions_asked >= 3):
            return {"cancelled": True}
        try:
            request_id = params.get("requestId")
            if not isinstance(request_id, str) or str(UUID(request_id)) != request_id:
                return {"cancelled": True}
        except ValueError:
            return {"cancelled": True}
        source = params.get("questions")
        if not isinstance(source, list) or not 1 <= len(source) <= 3 - self.questions_asked:
            return {"cancelled": True}

        def visible(text, limit):
            if not isinstance(text, str):
                return ""
            return " ".join("".join(ch if not unicodedata.category(ch).startswith("C") else " "
                                    for ch in text).split())[:limit]

        prompts = []
        seen = set()
        for row in source:
            if not isinstance(row, dict):
                return {"cancelled": True}
            key = row.get("id")
            question = visible(row.get("question"), 450)
            if not isinstance(key, str) or not 1 <= len(key) <= 80 or key in seen or not question:
                return {"cancelled": True}
            seen.add(key)
            options = row.get("options", [])
            if not isinstance(options, list) or len(options) > 5:
                return {"cancelled": True}
            labels = [(item.get("label"), visible(item.get("label"), 90)) for item in options
                      if isinstance(item, dict)]
            if len(labels) != len(options) or any(not label or len(raw) > 256 for raw, label in labels):
                return {"cancelled": True}
            body = "DSH 需要补充信息。\n" + question
            if labels:
                body += "\n" + "\n".join(f"{i}. {label}" for i, (_, label) in enumerate(labels, start=1))
                body += "\n可回复选项编号或自己的答案。"
                if row.get("multiSelect") is True:
                    body += "多选时用逗号分隔编号。"
            prompts.append((key, body, labels, row.get("multiSelect") is True))
        self.questions_asked += len(prompts)
        answers = []
        for key, body, labels, multiple in prompts:
            try:
                answer = await self.context.request("waiting_input", {"prompt": body})
            except WorkError:
                return {"cancelled": True}
            if not self.context.live() or not isinstance(answer, str) or not 0 < len(answer) <= 4096:
                return {"cancelled": True}
            answer = answer.strip()
            choice = answer.replace("，", ",").split(",") if multiple else [answer]
            selection = {str(i): raw for i, (raw, _) in enumerate(labels, start=1)}
            selection.update((label, raw) for raw, label in labels if label not in selection)
            if all(item.strip() in selection for item in choice):
                selected = list(dict.fromkeys(selection[item.strip()] for item in choice))
                answers.append({"id": key, "selected": selected})
            else:
                answers.append({"id": key, "selected": [], "custom": answer})
        return {"answers": answers}

    async def send(self, frame):
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **frame}, ensure_ascii=False).encode() + b"\n")
        await self.process.stdin.drain()

    async def call(self, method, params):
        self.sequence += 1
        ident = self.sequence
        await self.send({"id": ident, "method": method, "params": params})
        while True:
            line = await self.process.stdout.readline()
            if not line or len(line) > 1024 * 1024:
                raise EngineError("invalid_engine_event")
            try:
                frame = json.loads(line)
            except ValueError:
                raise EngineError("invalid_engine_event") from None
            if not isinstance(frame, dict) or frame.get("jsonrpc") != "2.0":
                raise EngineError("invalid_engine_event")
            if isinstance(frame.get("method"), str):
                if "id" in frame:
                    if method not in ("session/prompt", "session/wait"):
                        raise EngineError("model_relay_denied")
                    if frame["method"] == "approval/request":
                        approval = frame.get("params", {})
                        permitted = (isinstance(approval, dict) and approval.get("sessionId") == self.session
                                     and approval.get("toolName") in self.relay.permitted
                                     and self.context.authorized())
                        result = {"outcome": "allowed-once" if permitted else "rejected"}
                    elif frame["method"] == "user-question/ask":
                        result = await self._question(frame.get("params"))
                    else:
                        result = await self.relay.handle(frame)
                    await self.send({"id": frame["id"], "result": result})
                elif frame["method"] == "session.event":
                    notice = frame.get("params")
                    if isinstance(notice, dict) and notice.get("sessionId") == self.session:
                        event = notice.get("event")
                        if not isinstance(event, dict) or len(self.events) == 256:
                            raise EngineError("invalid_engine_event")
                        self.events.append(event)
                        if event.get("type") in ("turn/start", "turn/end", "tool/call", "tool/result"):
                            await self.context.progress({"engine": "dsh", "stage": event["type"]})
                continue
            if (type(frame.get("id")) is not int or frame["id"] != ident or "error" in frame
                    or not isinstance(frame.get("result"), dict)):
                raise EngineError("agent_execution_failed")
            return frame["result"]

    async def run(self, cwd, goal, model, effort=DEFAULT_EFFORT):
        initialized = await self.call("initialize", {
            "cwd": str(cwd), "model": model, "provider": "deepseek-official", "reasoningEffort": effort,
            "approvalRequests": True, "capabilities": {"userQuestions": _QUESTION_TOOL in self.relay.permitted},
        })
        if initialized.get("serverInfo", {}).get("name") != "deepseek-harness-sdk-runtime":
            raise EngineError("invalid_engine_event")
        params = {"sessionId": self.session}
        queued = await self.call("session/prompt", {**params, "contentBlocks": [{"type": "text", "text": goal}]})
        if not isinstance(queued.get("messageId"), str):
            raise EngineError("invalid_engine_event")
        await self.call("session/wait", params)
        result = result_from_events(self.events, self.session, queued["messageId"], self.relay.permitted)
        await self.call("shutdown", {})
        return result


def result_from_events(events, session, message, permitted=()):
    turn = None
    seen = False
    answer = None
    ended = False
    for event in events:
        kind, data = event.get("type"), event.get("data")
        if not isinstance(data, dict):
            continue
        if kind == "turn/start":
            if turn is not None or type(data.get("turn")) is not int:
                raise EngineError("invalid_engine_event")
            turn = data["turn"]
        elif kind == "user/message" and turn is not None and data.get("id") == message:
            seen = True
        elif kind == "assistant/message" and seen and data.get("turn") == turn:
            if ended or data.get("interrupted"):
                raise EngineError("invalid_engine_event")
            value = data.get("message")
            blocks = value.get("content") if isinstance(value, dict) else None
            if not isinstance(blocks, list) or any(
                not isinstance(block, dict) or block.get("type") not in ("text", "reasoning", "thinking", "tool-call")
                or (block["type"] == "tool-call" and block.get("name") not in permitted) for block in blocks
            ):
                raise EngineError("invalid_engine_event")
            if all(block.get("type") != "tool-call" for block in blocks):
                reply = "\n".join(block["text"] for block in blocks
                                  if block.get("type") == "text" and isinstance(block.get("text"), str)).strip()
                if reply:
                    answer = reply
        elif kind == "turn/end" and seen and data.get("turn") == turn:
            ended = data.get("reason") == {"kind": "completed"}
        elif kind in ("tool/call", "tool/result") and not permitted:
            raise EngineError("computer_use_unavailable")
    if not ended or not answer or len(answer) > 16_000:
        raise EngineError("agent_execution_failed")
    return EngineResult(answer, session)


def dsh_selection(options):
    model = options.get("_model") or options.get("model", DEFAULT_MODEL)
    effort = options.get("_effort") or options.get("effort", DEFAULT_EFFORT)
    if not isinstance(model, str) or model not in _MODELS:
        raise EngineError("engine_model_unavailable")
    if effort not in _EFFORTS:
        raise EngineError("engine_effort_unavailable")
    return model, effort


async def dsh_models(options, state):
    model, effort = dsh_selection(options)
    if isinstance(options.get("desktop"), dict) and options["desktop"].get("app_verified") is True:
        from .handoff import desktop_host, desktop_models
        try:
            async with desktop_host(options, state):
                rows = await desktop_models(options)
            if rows:
                for row in rows:
                    row["is_default"] = row["model"] == model
                    if row["is_default"] and effort in row["efforts"]:
                        row["default_effort"] = effort
                return rows
        except EngineError:
            if not options.get("executable"):
                raise
    await asyncio.to_thread(verified_installation, options)
    return [{"engine": "dsh", "model": name, "efforts": list(_EFFORTS),
             "default_effort": effort if name == model else DEFAULT_EFFORT, "is_default": name == model}
            for name in (DEFAULT_MODEL, "deepseek-v4-pro", "deepseek-v4-flash")]


def background_api_key(options):
    """Only the local Worker relay sees this key. Never inherit it into DSH or a tool."""
    from .files import _safe_read

    try:
        if "api_key_file" in options:
            source = Path(options["api_key_file"])
            if not source.is_absolute() or str(source).startswith(("\\\\", "//")) or not source.is_file():
                raise ValueError
            with _safe_read(source) as f:
                data = f.read(4097)
            if len(data) > 4096:
                raise ValueError
            key = data.decode("utf-8-sig").strip()
        else:
            key = os.environ.get("FFA_WORK_DEEPSEEK_API_KEY", "").strip()
        if not re.fullmatch(r"[!-~]{1,4096}", key):
            raise ValueError
        return key
    except (OSError, ValueError, TypeError, WorkError):
        raise EngineError("dsh_api_key_missing") from None


async def run_dsh(options, workspace, goal, mode, context, state, *, process_factory=None,
                  credentials=None, send=_model_http, tools=None, app_workspace=None):
    model, effort = dsh_selection(options)
    if mode == "app":
        from .handoff import desktop_host, run_desktop_dsh
        async with desktop_host(options, state):
            if tools is None and app_workspace is None:
                return await run_desktop_dsh(options, workspace, goal, context, model=model, effort=effort)
            if tools is None or not tools.edit_files or tools.cwd != workspace or app_workspace is None:
                raise EngineError("engine_edit_scope_required")
            if not context.live():
                raise EngineError("permission_denied")
            async with tools.serve() as (url, token):
                address = urlsplit(url)
                if address.scheme != "http" or address.hostname != "127.0.0.1" or address.path != "/mcp":
                    raise EngineError("engine_unavailable")
                result = await run_desktop_dsh(options, app_workspace, goal, context, model=model, effort=effort,
                                               edit={"port": address.port, "token": token})
            return replace(result, tool_receipts=tuple(tools.receipts))
    if process_factory is None:
        from .scripts import process_stream
        process_factory = process_stream
    key = credentials() if credentials is not None else await asyncio.to_thread(background_api_key, options)
    if not isinstance(key, str) or not key.strip():
        raise EngineError("dsh_api_key_missing")
    executable, archive = await asyncio.to_thread(verified_installation, options, archive=True)
    task = task_key(context)
    home = Path(state) / "dsh" / task
    cwd = home / "work"
    await asyncio.to_thread(cwd.mkdir, parents=True, exist_ok=False)
    here = Path(__file__).parent
    argv = [str(executable), "--expose-internals", "--preserve-symlinks", "--preserve-symlinks-main",
            "--require", str(here / "dsh_model_bridge.cjs"),
            str(archive / "dsh/node_modules/@deepseek-ai/dsh/lib/bin.js"),
            "--profile", "sdk-minimal", "--patch", str(here / "dsh_readonly.yml")]
    env = process_environment()
    env.update({"ELECTRON_RUN_AS_NODE": "1", "HOME": str(home), "DSH_HOME": str(home),
                "DSH_TELEMETRY_MODE": "DISABLED",
                "DEEPSEEK_API_KEY": "worker-model-placeholder",
                "DEEPSEEK_BASE_URL": "https://worker-model.invalid/anthropic"})
    async with AsyncExitStack() as stack:
        entries = []
        permitted = set(tools.names if tools else ())
        if options.get("interactive_questions", True) is True and callable(getattr(context, "request", None)):
            entries.extend([{"id": "worker-user-questions", "name": "@deepseek-ai/dsh-user-questions"},
                            {"id": "worker-ask-user", "name": "@deepseek-ai/dsh-tool-ask-user"}])
            permitted.add(_QUESTION_TOOL)
            env["FFA_WORK_INTERACTIVE"] = "1"
        if tools is not None and tools.names:
            url, token = await stack.enter_async_context(tools.serve())
            config = {"serverName": "worker_project", "transport": "streamable-http", "url": url,
                      "headers": {"Authorization": "Bearer " + token}, "startupTimeoutMs": 5000,
                      "toolCallTimeoutMs": 300000, "failOnStartupError": True, "reconnect": {"enabled": False}}
            entries.append({"id": "worker-project-tools", "name": "@deepseek-ai/dsh-mcp-client", "config": config})
            env["FFA_WORK_MCP_URL"] = url
        if entries:
            patch = home / "project.yml"
            definition = [{"insert": entries}]
            await asyncio.to_thread(patch.write_text, json.dumps(definition), encoding="utf-8")
            stack.callback(patch.unlink, missing_ok=True)
            argv.extend(["--patch", str(patch)])
        relay = ModelRelay(key, model, context, send, permitted=permitted, effort=effort)
        process = await stack.enter_async_context(process_factory(argv, cwd=cwd, env=env))
        async def drain_errors():
            if process.stderr is not None:
                while await process.stderr.read(16384):
                    pass

        errors = asyncio.create_task(drain_errors())
        try:
            result = await DshSession(process, relay, task, context).run(cwd, goal, model, effort)
            if tools and (tools.uncertain or tools.mutation_active):
                raise EngineError("outcome_unknown")
            return replace(result, model=model, effort=effort,
                           tool_receipts=tuple(tools.receipts) if tools else ())
        except (EngineError, asyncio.CancelledError):
            if tools and (tools.uncertain or tools.mutation_active):
                raise EngineError("outcome_unknown") from None
            raise
        finally:
            errors.cancel()
            await asyncio.gather(errors, return_exceptions=True)
