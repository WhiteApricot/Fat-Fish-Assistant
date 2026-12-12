"""One-task MCP broker for approved local operations."""

import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
from hmac import compare_digest
import json
import os
from pathlib import Path
import secrets
import stat
from uuid import uuid4

from aiohttp import web

from .engines import EngineError
from .files import _combined, _safe_read, locked_parent
from .policy import WorkError
from .scripts import run_script


_TEXT_LIMIT = 32_768


def _file_scope(value):
    if not isinstance(value, list) or len(value) > 64:
        return []
    if any(not isinstance(item, str) or not 1 <= len(item) <= 240 or
           any(ord(character) < 32 for character in item) or
           any(part.lower() == ".git" for part in item.replace("\\", "/").split("/")) for item in value):
        raise EngineError("invalid_configuration")
    return list(dict.fromkeys(value))


class ProjectTools:
    def __init__(self, configuration, scope, workspace, context, *, desktop=False, desktop_approval="review",
                 edit=False, review_edits=True):
        self.config = configuration
        self.scope = scope
        self.cwd = workspace
        self.context = context
        self.receipts = []
        self.active = set()
        self.count = 0
        self.definitions = {}
        self.uncertain = False
        self.mutation_active = False
        self.bound_window = None
        self.window_policy = None
        self.review_edits = review_edits
        self.review_desktop = desktop_approval == "review"
        self.edit_files = _file_scope(scope.get("edit_files")) if edit else []
        self.read_files = list(dict.fromkeys(_file_scope(scope.get("read_files")) + self.edit_files))
        if self.read_files:
            self._tool("read_file", "Read a locally registered text file from this project.", {
                "file": {"type": "string", "enum": self.read_files},
            })
        if isinstance(scope.get("test_script"), str) and scope["test_script"] and not edit:
            self._tool("run_tests", "Run the one locally registered test preset for this project.", {})
        if self.edit_files:
            description = ("Stage complete UTF-8 text in the isolated project copy. Use the SHA-256 from read_file, "
                           "or null to create a registered missing file.")
            if self.review_edits:
                description += " The owner reviews each write. A separate patch approval applies changes to the original project."
            self._tool("write_file", description, {
                "file": {"type": "string", "enum": self.edit_files},
                "expected_sha256": {"type": ["string", "null"]},
                "content": {"type": "string"},
            })
        if desktop and isinstance(scope.get("computer_window"), str):
            from .native_cua import bind_window
            self.window_policy = configuration["computer_windows"][scope["computer_window"]]
            if desktop_approval not in ("review", "full"):
                raise EngineError("invalid_agent_request")
            if desktop_approval == "full" and (context.role != "owner"
                                                or self.window_policy.get("approval_mode") != "full"):
                raise EngineError("permission_denied")
            self.bound_window = bind_window(self.window_policy, context)
            self._tool("computer_action", "Inspect or operate the one locally approved application window.", {
                "action": {"type": "string", "enum": ["observe", "click", "type", "scroll"]},
                "arguments": {"type": "object"},
            })

    def _tool(self, name, description, fields):
        self.definitions[name] = {
            "name": name, "description": description,
            "inputSchema": {"type": "object", "properties": fields, "required": list(fields),
                            "additionalProperties": False},
        }

    @property
    def names(self):
        return frozenset("mcp__worker_project__" + name for name in self.definitions)

    def _read_bytes(self, relative, *, missing=False):
        local = {"roots": {"project": str(self.cwd)}}
        root, item = _combined(local, "project", relative, missing=missing)
        with locked_parent(root, item):
            return self._read_item(item, missing=missing)

    @staticmethod
    def _read_item(item, *, missing=False):
        if missing and not item.exists():
            return None
        with _safe_read(item) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > _TEXT_LIMIT:
                raise EngineError("target_unavailable")
            data = stream.read(_TEXT_LIMIT + 1)
        if len(data) > _TEXT_LIMIT or b"\x00" in data:
            raise EngineError("target_unavailable")
        data.decode("utf-8-sig")
        return data

    def _write(self, relative, expected, data):
        local = {"roots": {"project": str(self.cwd)}}
        root, item = _combined(local, "project", relative, missing=expected is None)
        temporary = item.with_name(f".ffa-{uuid4().hex}.tmp")
        with locked_parent(root, item):
            prior = self._read_item(item, missing=expected is None)
            if (None if prior is None else sha256(prior).hexdigest()) != expected:
                raise EngineError("target_changed")
            if not self.context.live():
                raise EngineError("permission_denied")
            try:
                with temporary.open("xb") as output:
                    output.write(data)
                if not self.context.live():
                    raise EngineError("permission_denied")
                if prior is None:
                    if os.name == "nt":
                        temporary.rename(item)
                    else:
                        os.link(temporary, item)
                else:
                    os.chmod(temporary, stat.S_IMODE(item.stat().st_mode))
                    temporary.replace(item)
            finally:
                temporary.unlink(missing_ok=True)

    async def _approve(self, prompt, action):
        if not self.context.live():
            raise EngineError("permission_denied")
        approved = await self.context.request("waiting_approval", {"prompt": prompt, "action": action})
        if approved is not True or not self.context.live():
            raise EngineError("approval_denied")

    async def invoke(self, name, arguments):
        if self.uncertain:
            raise EngineError("outcome_unknown")
        if not self.context.authorized() or name not in self.definitions or not isinstance(arguments, dict):
            raise EngineError("permission_denied")
        if self.count >= 8:
            raise EngineError("engine_tool_limit")
        self.count += 1
        if name == "read_file" and set(arguments) == {"file"} and arguments["file"] in self.read_files:
            path = arguments["file"]
            data = await asyncio.to_thread(self._read_bytes, path, missing=path in self.edit_files)
            output = json.dumps({"sha256": sha256(data).hexdigest() if data is not None else None,
                                 "content": data.decode("utf-8-sig") if data is not None else None}, ensure_ascii=False)
            if len(output.encode("utf-8")) > 40_000:
                raise EngineError("target_unavailable")
            receipt = {"tool": name, "target": path, "verified": True}
        elif name == "write_file" and set(arguments) == {"file", "expected_sha256", "content"}:
            path, expected, content = (arguments[key] for key in ("file", "expected_sha256", "content"))
            if (path not in self.edit_files or not isinstance(content, str) or "\x00" in content or
                    (expected is not None and (not isinstance(expected, str) or len(expected) != 64 or
                                               any(ch not in "0123456789abcdef" for ch in expected)))):
                raise EngineError("invalid_argument")
            data = content.encode("utf-8")
            if len(data) > _TEXT_LIMIT:
                raise EngineError("invalid_argument")
            current = await asyncio.to_thread(self._read_bytes, path, missing=expected is None)
            if (None if current is None else sha256(current).hexdigest()) != expected:
                raise EngineError("target_changed")
            digest = sha256(data).hexdigest()
            if self.review_edits:
                await self._approve(f"批准更新隔离副本中的文件「{path}」吗？原仓库的补丁应用需要单独确认。",
                                    {"tool": name, "file": path, "before_sha256": expected,
                                     "after_sha256": digest, "bytes": len(data)})
            self._write(path, expected, data)
            receipt = {"tool": name, "target": path, "sha256": digest, "verified": True}
            output = json.dumps({"sha256": digest, "bytes": len(data)})
        elif name == "run_tests" and not arguments and not any(row["tool"] == name for row in self.receipts):
            script_id = self.scope["test_script"]
            spec = self.config.get("scripts", {}).get(script_id, {})
            if (not isinstance(spec.get("cwd"), str)
                    or Path(spec["cwd"]).resolve(strict=True) != self.cwd):
                raise EngineError("permission_denied")
            result = await run_script(self.config, {"script_id": script_id, "args": {}}, 4_096)
            receipt = {"tool": name, "returncode": result["returncode"], "verified": True}
            output = json.dumps(result, ensure_ascii=False)
        elif name == "computer_action" and set(arguments) == {"action", "arguments"}:
            from .native_cua import ACTIONS, execute_registered
            if not self.context.live():
                raise EngineError("permission_denied")
            action = arguments["action"]
            args = arguments["arguments"]
            if (not isinstance(action, str) or action not in ACTIONS or not isinstance(args, dict) or
                    len(json.dumps(args, ensure_ascii=False).encode("utf-8")) > 1000):
                raise EngineError("invalid_argument")
            if action != "observe" and self.review_desktop:
                await self._approve(f"批准在已登记窗口「{self.scope['computer_window']}」执行此操作吗？",
                                    {"tool": name, "window": self.scope["computer_window"],
                                     "action": action, "arguments": args})
            self.mutation_active = action != "observe"
            try:
                result = await execute_registered(self.window_policy, action, args, self.context,
                                                  expected_window=self.bound_window)
            except WorkError as error:
                if error.code == "outcome_unknown":
                    self.uncertain = True
                raise
            finally:
                self.mutation_active = False
            receipt = {"tool": name, "action": arguments["action"], "verified": True}
            output = json.dumps(result, ensure_ascii=False)
        else:
            raise EngineError("invalid_argument")
        if not self.context.authorized():
            raise EngineError("permission_denied")
        self.receipts.append(receipt)
        await self.context.progress({"engine": "dsh", "stage": "verified_tool", **receipt})
        return output

    @asynccontextmanager
    async def serve(self):
        token = secrets.token_urlsafe(32)
        active = self.active

        async def rpc(request):
            if not compare_digest(request.headers.get("Authorization", ""), "Bearer " + token):
                return web.Response(status=403)
            if request.headers.get("Origin") or not self.context.authorized():
                return web.Response(status=403)
            try:
                message = await request.json()
            except (ValueError, TypeError):
                return web.Response(status=400)
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                return web.Response(status=400)
            if "id" not in message:
                return web.Response(status=202)
            reply = {"jsonrpc": "2.0", "id": message["id"]}
            method, params = message.get("method"), message.get("params", {})
            if not isinstance(params, dict):
                return web.Response(status=400)
            if method == "initialize":
                result = {"protocolVersion": params.get("protocolVersion", "2025-03-26"),
                          "capabilities": {"tools": {}}, "serverInfo": {"name": "worker_project", "version": "1"}}
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": list(self.definitions.values())}
            elif method == "tools/call":
                if active:
                    return web.Response(status=409)
                task = asyncio.create_task(self.invoke(params.get("name"), params.get("arguments", {})))
                active.add(task)
                try:
                    output = await task
                    result = {"content": [{"type": "text", "text": output}]}
                except (WorkError, OSError, UnicodeError, TypeError) as error:
                    code = error.code if isinstance(error, WorkError) else "local_operation_failed"
                    result = {"isError": True, "content": [{"type": "text", "text": code}]}
                finally:
                    active.discard(task)
            else:
                return web.json_response({**reply, "error": {"code": -32601, "message": "Unknown method"}})
            return web.json_response({**reply, "result": result})

        app = web.Application(client_max_size=65536)
        app.router.add_post("/mcp", rpc)
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=1)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        try:
            await site.start()
            (_, port), = runner.addresses
            yield f"http://127.0.0.1:{port}/mcp", token
        finally:
            stopped = list(active)
            for task in stopped:
                task.cancel()
            await asyncio.gather(*stopped, return_exceptions=True)
            await runner.cleanup()
