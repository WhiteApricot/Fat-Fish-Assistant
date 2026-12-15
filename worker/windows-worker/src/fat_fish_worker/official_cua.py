"""Per-task stdio bridge to the official Windows DSH cua-mcp profile."""
import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import os
import tempfile
from pathlib import Path

from .engines import EngineError, process_environment, task_key
from .project_tools import ProjectTools
from .scripts import process_stream


def installation(state):
    try:
        spec = json.loads((state / "official-cua.json").read_text(encoding="utf8"))
        root = Path(spec["root"])
        if not root.is_absolute():
            raise ValueError
        node = root / "node_modules/node-win-x64/bin/node.exe"
        cli = root / "node_modules/@deepseek-ai/dsh/lib/bin.js"
        for key, path in (("node", node), ("cli", cli)):
            with path.open("rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() != spec[key]:
                    raise ValueError
        return node, cli
    except (TypeError, KeyError, ValueError, OSError):
        raise EngineError("computer_use_unavailable") from None


class OfficialCUA(ProjectTools):
    def __init__(self, context, state):
        super().__init__({}, {}, state, context)
        self.state = state
        self.sequence = 0
        self.ran = False

    async def send(self, **payload):
        if not self.context.authorized():
            raise EngineError("permission_denied")
        self.pipe.stdin.write((json.dumps(dict(jsonrpc="2.0", **payload)) + "\n").encode())
        await self.pipe.stdin.drain()

    async def consent(self, params):
        labels = params["requestedSchema"]["properties"]["decision"]["enum"]
        if not isinstance(labels, list) or not 1 <= len(labels) <= 10 or not all(
                isinstance(label, str) and label.strip() and label.isprintable() for label in labels):
            return {"action": "decline"}
        options = "\n".join(f"{i}. {label}" for i, label in enumerate(labels, 1))
        prompt = f"DSH Computer Use 授权请求\n{params['message']}\n{options}\n请按序号选择。"
        answer = await self.context.request("waiting_input", {"prompt": prompt})
        if answer.strip() not in {str(i) for i in range(1, len(labels) + 1)}:
            return {"action": "decline"}
        return {"action": "accept", "content": {"decision": labels[int(answer.strip()) - 1]}}

    async def rpc(self, method, params):
        self.sequence += 1
        ident = f"ffa-{self.sequence}"
        await self.send(id=ident, method=method, params=params)
        while self.context.authorized():
            line = await self.pipe.stdout.readline()
            if not line:
                raise EngineError("computer_use_unavailable")
            if not line.startswith(b"{"):
                continue
            data = json.loads(line)
            if data.get("id") == ident and "method" not in data:
                if "result" not in data:
                    raise EngineError("agent_execution_failed")
                return data["result"]
            if "id" in data:
                if data.get("method") == "elicitation/create":
                    await self.send(id=data["id"], result=await self.consent(data["params"]))
                elif data.get("method") == "ping":
                    await self.send(id=data["id"], result={})
                else:
                    await self.send(id=data["id"], error={"code": -32601, "message": "Unsupported method"})
        raise EngineError("permission_denied")

    @asynccontextmanager
    async def connect(self):
        if self.context.role != "owner":
            raise EngineError("permission_denied")
        node, cli = await asyncio.to_thread(installation, self.state)
        with tempfile.TemporaryDirectory(prefix="ffa-cua-" + task_key(self.context), ignore_cleanup_errors=True) as folder:
            async with self._session(node, cli, Path(folder).resolve()):
                yield self

    @asynccontextmanager
    async def _session(self, node, cli, home):
        for folder in ("work", "roaming", "local", "temp"):
            (home / folder).mkdir()
        env = process_environment()
        env.update(HOME=str(home), USERPROFILE=str(home), DSH_HOME=str(home / ".dsh"),
                   APPDATA=str(home / "roaming"), LOCALAPPDATA=str(home / "local"),
                   TMP=str(home / "temp"), TEMP=str(home / "temp"), DSH_TELEMETRY_MODE="DISABLED",
                   DSH_CUA_WORKSPACE=str(home / "work"), DSH_CUA_CONSENT="elicit",
                   PATH=str(node.parent) + os.pathsep + env.get("PATH", ""))
        argv = [str(node), "--expose-internals", str(cli), "--profile", "cua-mcp"]
        async with process_stream(argv, cwd=home, env=env) as self.pipe:
            async def drain():
                while await self.pipe.stderr.read(8192):
                    pass
            reader = asyncio.create_task(drain())
            try:
                async with asyncio.timeout(40):
                    await self.rpc("initialize", dict(protocolVersion="2025-06-18",
                                   capabilities={"elicitation": {"form": {}}},
                                   clientInfo={"name": "ffa-worker", "version": "1"}))
                    await self.send(method="notifications/initialized")
                    tools = (await self.rpc("tools/list", {}))["tools"]
                    self.definitions = {tool["name"]: tool for tool in tools}
                    if set(self.definitions) != {"cua_get_api_reference", "cua_run_code", "cua_reset"}:
                        raise EngineError("computer_use_unavailable")
                yield self
            finally:
                reader.cancel()
                await asyncio.gather(reader, return_exceptions=True)

    async def invoke(self, name, arguments):
        if name not in self.definitions or not isinstance(arguments, dict) or self.uncertain:
            raise EngineError("invalid_argument")
        self.mutation_active = name == "cua_run_code"
        try:
            result = await self.rpc("tools/call", {"name": name, "arguments": arguments})
        except BaseException:
            self.uncertain = self.mutation_active
            raise
        finally:
            self.mutation_active = False
        if not self.context.authorized():
            raise EngineError("permission_denied")
        if not result.get("isError"):
            self.ran |= name == "cua_run_code"
            self.receipts.append({"tool": name})
        # The DSH model relay accepts text; never turn raw image bytes into prompt text.
        parts = [part.get("text", "") if part.get("type") == "text" else
                 "Non-text output. Use UI Automation or OCR for text." for part in result.get("content", ())]
        return ("Error: " if result.get("isError") else "") + "\n".join(parts)
