"""Scope every DSH read step and resume request to one FFA task."""

import asyncio
from dataclasses import dataclass
import hashlib
import json

from fat_fish.external_platform.dsh_stdio import DshProtocolError


@dataclass(frozen=True)
class SessionScope:
    instance: str
    principal: str
    conversation: str
    task: str

    @property
    def session_id(self):
        parts = (self.instance, self.principal, self.conversation, self.task)
        if any(not isinstance(part, str) or not part or len(part) > 4096 for part in parts):
            raise ValueError("Invalid DSH session scope")
        digest = hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()
        return f"ffa-n02-{digest}"


@dataclass(frozen=True)
class ReadTurnReceipt:
    session_id: str
    message_id: str
    events: tuple[dict, ...]

    def assistant_text(self, *, required_tool=None):
        """Project a single committed reply correlated to the queued prompt."""
        turn = None
        prompt_seen = False
        completed = False
        reply = None
        requested_call = None
        call_step = None
        tool_result_seen = False
        for event in self.events:
            event_type = event.get("type")
            data = event.get("data")
            if event_type not in {"turn/start", "user/message", "assistant/message", "tool/call", "tool/result", "turn/end"}:
                continue
            if not isinstance(data, dict) or completed:
                raise DshProtocolError("Unexpected DSH turn event")
            if event_type == "turn/start":
                number = data.get("turn")
                if turn is not None or type(number) is not int or number < 0:
                    raise DshProtocolError("Unexpected DSH turn start")
                turn = number
            elif event_type == "user/message":
                source = data.get("source")
                if (turn is not None and reply is None and data.get("id") != self.message_id
                        and isinstance(source, dict) and source.get("kind") == "runtime-context"
                        and source.get("form") == "snapshot"):
                    # rc.5 records its own per-turn context as a user-role message.
                    continue
                if turn is None or prompt_seen or data.get("id") != self.message_id:
                    raise DshProtocolError("DSH prompt does not match turn")
                prompt_seen = True
            elif event_type == "assistant/message":
                if not prompt_seen or data.get("turn") != turn or data.get("interrupted") or reply is not None:
                    raise DshProtocolError("Unexpected DSH assistant message")
                message = data.get("message")
                blocks = message.get("content") if isinstance(message, dict) else None
                if not isinstance(blocks, list) or any(not isinstance(block, dict) for block in blocks):
                    raise DshProtocolError("Invalid DSH content blocks")
                tool_calls = [block for block in blocks if block.get("type") == "tool-call"]
                if tool_calls:
                    step = data.get("step")
                    if len(tool_calls) != 1:
                        raise DshProtocolError("Expected one DSH tool request")
                    call = tool_calls[0]
                    if (required_tool is None or requested_call is not None
                            or type(step) is not int or step < 1
                            or any(block.get("type") not in {"tool-call", "thinking"} for block in blocks)
                            or call.get("name") != required_tool[0] or not isinstance(call.get("id"), str)
                            or not call["id"] or not _empty_arguments(call.get("arguments"))):
                        raise DshProtocolError("Unexpected DSH tool request")
                    requested_call = call["id"], step
                    continue
                if (required_tool is not None and (not tool_result_seen or type(data.get("step")) is not int
                                                   or data["step"] <= call_step)
                        or any(block.get("type") not in {"text", "thinking"} for block in blocks)):
                    raise DshProtocolError("Unexpected DSH output content")
                parts = [block.get("text") for block in blocks if block.get("type") == "text"]
                if any(not isinstance(part, str) for part in parts):
                    raise DshProtocolError("Invalid DSH output text")
                reply = "\n".join(parts).strip()
            elif event_type == "tool/call":
                if (required_tool is None or requested_call is None or call_step is not None
                        or reply is not None or data.get("turn") != turn
                        or (data.get("callId"), data.get("step")) != requested_call
                        or data.get("name") != required_tool[0] or not _empty_arguments(data.get("arguments"))):
                    raise DshProtocolError("Unexpected DSH tool execution")
                call_step = requested_call[1]
            elif event_type == "tool/result":
                message = data.get("message")
                if (required_tool is None or call_step is None or tool_result_seen or reply is not None
                        or data.get("turn") != turn or data.get("step") != call_step
                        or not isinstance(message, dict) or message.get("role") != "tool"
                        or message.get("toolCallId") != requested_call[0] or message.get("isError") is not False
                        or message.get("content") != [{"type": "text", "text": required_tool[1]}]):
                    raise DshProtocolError("Unexpected DSH tool result")
                tool_result_seen = True
            else:
                if not prompt_seen or data.get("turn") != turn or data.get("reason") != {"kind": "completed"}:
                    raise DshProtocolError("DSH turn did not complete")
                completed = True
        if not completed or not reply or len(reply) > 16000:
            raise DshProtocolError("DSH turn has no usable committed reply")
        return reply


def _empty_arguments(arguments):
    if not isinstance(arguments, str) or len(arguments) > 64:
        return False
    try:
        return json.loads(arguments) == {}
    except ValueError:
        return False


class DshReadSessions:
    """Use an explicitly validated read-only runtime composition and one active turn."""

    def __init__(self, transport, *, authorize):
        self.transport = transport
        self.authorize = authorize
        self._ready = False
        self._turn_lock = asyncio.Lock()

    async def initialize(self, *, cwd, model, provider="deepseek-official"):
        reply = await self.transport.call("initialize", {
            "cwd": cwd, "provider": provider, "model": model,
            "approvalRequests": True, "capabilities": {"userQuestions": True},
        })
        if not isinstance(reply, dict) or reply.get("serverInfo", {}).get("name") != "deepseek-harness-sdk-runtime":
            raise DshProtocolError("Unexpected DSH runtime identity")
        self._ready = True

    async def turn(self, scope, text, *, resume_id=None):
        if not self._ready or not isinstance(text, str) or not text.strip() or len(text) > 16000:
            raise ValueError("DSH session not ready or request invalid")
        session = scope.session_id
        if resume_id is not None and resume_id != session:
            raise PermissionError("DSH checkpoint is outside the requested scope")
        async with self._turn_lock:
            if not await self.authorize(scope):
                raise PermissionError("DSH read scope unavailable")
            try:
                return await self._turn(scope, session, text, resume_id)
            except (Exception, asyncio.CancelledError):
                self._ready = False
                await self.transport.close()
                raise

    async def _turn(self, scope, session, text, resume_id):
        params = {"sessionId": session}
        if resume_id is not None:
            await self.transport.call("session/resume", params)
        if not await self.authorize(scope):
            raise PermissionError("DSH read grant was revoked")
        events = []

        def notify(frame):
            data = frame.get("params")
            if (frame.get("method") == "session.event" and isinstance(data, dict)
                    and data.get("sessionId") == session and isinstance(data.get("event"), dict)):
                if len(events) >= 256:
                    raise DshProtocolError("DSH event budget exceeded")
                events.append(data["event"])

        reply = await self.transport.call("session/prompt", {
            **params, "contentBlocks": [{"type": "text", "text": text}],
        }, notify=notify)
        message_id = reply.get("messageId") if isinstance(reply, dict) else None
        if not isinstance(message_id, str) or not message_id:
            raise DshProtocolError("DSH did not acknowledge the prompt")
        await self.transport.call("session/wait", params, notify=notify)
        if not await self.authorize(scope):
            raise PermissionError("DSH read grant was revoked")
        return ReadTurnReceipt(session, message_id, tuple(events))
