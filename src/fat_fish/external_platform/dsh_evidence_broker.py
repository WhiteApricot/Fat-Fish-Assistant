"""Serve exactly one task's pre-admitted evidence to the isolated DSH relay."""

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path


TOOL_NAME = "mcp__ffa_evidence__read"
MAX_EVIDENCE_BYTES = 48_000


class ScopedEvidence:
    def __init__(self, payload, authorize):
        self.payload = payload.encode("utf-8")
        if not 0 < len(self.payload) <= MAX_EVIDENCE_BYTES:
            raise ValueError("DSH evidence is outside the tool budget")
        self.authorize = authorize
        self._claimed = False
        self.delivered = False

    @asynccontextmanager
    async def open(self, root):
        socket_path = root / "e.sock"
        if len(os.fsencode(socket_path)) > 107:
            raise ValueError("DSH scratch path is too long for its private tool socket")

        clients = set()

        def connect(reader, writer):
            task = asyncio.create_task(self._serve(reader, writer))
            clients.add(task)
            task.add_done_callback(clients.discard)

        server = await asyncio.start_unix_server(connect, path=socket_path, limit=64, backlog=1)
        try:
            socket_path.chmod(0o600)
            yield socket_path
        finally:
            server.close()
            for task in tuple(clients):
                task.cancel()
            await asyncio.gather(*clients, return_exceptions=True)
            await server.wait_closed()
            socket_path.unlink(missing_ok=True)

    async def _serve(self, reader, writer):
        try:
            request = await asyncio.wait_for(reader.readline(), 2)
            if request != b"read\n" or self._claimed or not await self.authorize() or self._claimed:
                return
            self._claimed = True
            writer.write(self.payload + b"\n")
            await asyncio.wait_for(writer.drain(), 2)
            self.delivered = True
        except (OSError, ValueError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    async def approve(self, frame, scope):
        params = frame.get("params")
        allowed = (not self._claimed and frame.get("method") == "approval/request"
                   and isinstance(params, dict) and params.get("sessionId") == scope.session_id
                   and params.get("toolName") == TOOL_NAME and isinstance(params.get("callId"), str)
                   and bool(params["callId"]) and await self.authorize())
        return {"outcome": "allowed-once" if allowed else "rejected"}


def write_tool_overlay(base, root, socket_path):
    relay = root / "relay.py"
    relay.write_bytes(Path(__file__).with_name("dsh_evidence_relay.py").read_bytes())
    args = json.dumps(["-I", "-S", str(relay), str(socket_path)])
    output = root / "evidence.yml"
    output.write_text(base.read_text(encoding="utf-8") + f"""
- insert:
    - id: ffa-scoped-evidence
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: ffa_evidence
        transport: stdio
        command: /usr/bin/python3
        args: {args}
        failOnStartupError: true
        startupTimeoutMs: 5000
        toolCallTimeoutMs: 5000
        reconnect:
          enabled: false
""", encoding="utf-8")
    return output
