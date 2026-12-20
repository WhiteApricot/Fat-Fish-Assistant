"""Short-lived chat credentials. The browser cannot select a principal or supply a role."""
import asyncio
from dataclasses import dataclass
from hashlib import sha256
import json
import os
import secrets
import tempfile
import time

from fat_fish.commands.contextual_intent import classify_scoped_intent
from fat_fish.communication.model import Account, ChatKind, Conversation
from fat_fish.external_platform.dsh_bili_settings import SettingsRequest
from fat_fish.persona.chat_settings import feature_enabled, LockedSetting
from fat_fish.persona.persona_reply import render
from fat_fish.persona.persona_settings import effective_notes
from .desktop_scope import member_role, member_snapshot, member_apply


@dataclass
class Grant:
    actor: object
    principal: str
    role: str
    until: float
    review: tuple = ()
    next_refresh: float = 0
    bot: str | None = None
    binding: str | None = None


def digest(code):
    return sha256(code.encode()).hexdigest()


class PanelAccess:
    def __init__(self, gateway, clock=time.monotonic):
        self.gateway = gateway
        self.file = gateway.path.with_name("panel-link.json")
        self.policy_file = gateway.path.with_name("panel-policy.json")
        self.clock = clock
        self.codes = {}
        self.sessions = {}
        self.key = secrets.token_hex(32)
        self.server = None
        self.busy = asyncio.Semaphore(12)

    async def start(self):
        self.server = await asyncio.start_server(self._call, "127.0.0.1", 0, limit=4 * 1024 * 1024)
        try:
            with tempfile.NamedTemporaryFile(dir=self.file.parent, delete=False, mode="w") as out:
                json.dump({"port": self.server.sockets[0].getsockname()[1], "key": self.key}, out)
            os.replace(out.name, self.file)
        except OSError:
            await self.close()
            raise

    async def close(self):
        self.sessions.clear()
        self.codes.clear()
        if self.server:
            self.server.close()
            await self.server.wait_closed()
        try:
            if json.loads(self.file.read_text()).get("key") == self.key:
                self.file.unlink()
        except (OSError, ValueError):
            pass

    def _expire(self):
        for registry in (self.codes, self.sessions):
            for key, grant in list(registry.items()):
                if grant.until <= self.clock():
                    registry.pop(key, None)

    def policy(self):
        policy = {"ttl": 180, "hours": 1, "members": True, "moderators": True}
        try:
            data = json.loads(self.policy_file.read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return policy
        except (ValueError, OSError) as exc:
            raise PermissionError("Panel policy unavailable") from exc
        if not isinstance(data, dict):
            raise PermissionError("Invalid panel policy")
        for field in policy:
            if field in data:
                if type(data[field]) is not type(policy[field]):
                    raise PermissionError("Invalid panel policy")
                policy[field] = data[field]
        if not (60 <= policy["ttl"] <= 600 and 1 <= policy["hours"] <= 24):
            raise PermissionError("Invalid panel policy interval")
        return policy

    def valid(self, grant):
        runtime = self.gateway.runtime
        if runtime is None or grant.until <= self.clock():
            return False
        try:
            if grant.role == "member" and not self.policy()["members"]:
                return False
            if grant.bot is not None:
                slot = runtime.connections.get(grant.actor.provider)
                if not slot or not slot.enabled or slot.provider.bot != grant.bot:
                    return False
                if not grant.binding or runtime.identities.active_binding_id(grant.actor, grant.principal) != grant.binding:
                    return False
            elif runtime.identities.resolve_principal(grant.actor)[0] != grant.principal:
                return False
            return member_role(runtime, grant.actor) == grant.role
        except PermissionError:
            return False

    async def admitted(self, grant, *, force):
        runtime = self.gateway.runtime
        if runtime is None:
            return False
        if (grant.bot is not None and grant.actor.provider.platform == "qq"
                and (force or self.clock() >= grant.next_refresh)):
            slot = runtime.connections.get(grant.actor.provider)
            if not slot or not slot.enabled or slot.provider.bot != grant.bot:
                return False
            if getattr(slot.provider, "requires_native_access", False):
                actor = grant.actor
                private = Conversation(actor.provider, grant.bot, ChatKind.PRIVATE, actor.subject, actor.subject)
                try:
                    await asyncio.wait_for(slot.provider.refresh_delivery_access(actor, private, runtime.identities), 6)
                except Exception:
                    return False
                grant.next_refresh = self.clock() + 30
        return self.valid(grant)

    def issue(self, actor, principal):
        self._expire()
        runtime = self.gateway.runtime
        role = member_role(runtime, actor)
        bot = runtime.connections[actor.provider].provider.bot if isinstance(actor, Account) else None
        binding = runtime.identities.active_binding_id(actor, principal) if bot is not None else None
        grant = Grant(actor, principal, role, self.clock() + self.policy()["ttl"], bot=bot, binding=binding)
        if not self.valid(grant):
            raise PermissionError
        for key, previous in list(self.codes.items()):
            if previous.principal == principal:
                del self.codes[key]
        if len(self.codes) >= 1024:
            raise PermissionError
        code = secrets.token_urlsafe(18)
        self.codes[digest(code)] = grant
        return code

    async def dispatch(self, data):
        self._expire()
        op = data["op"]
        if op == "redeem":
            grant = self.codes.pop(digest(data["code"]), None)
            if not grant or not await self.admitted(grant, force=True) or len(self.sessions) >= 1024:
                raise PermissionError
            token = secrets.token_hex(32)
            grant.until = self.clock() + 3600 * self.policy()["hours"]
            self.sessions[token] = grant
            return {"session": token, "role": grant.role, "subject": grant.principal}
        token = data["session"]
        grant = self.sessions.get(token)
        if (op == "logout" or not grant or not await self.admitted(grant, force=op != "check")
                or self.sessions.get(token) is not grant):
            self.sessions.pop(token, None)
            raise PermissionError
        if op == "check":
            return {"role": grant.role, "subject": grant.principal}
        runtime = self.gateway.runtime

        group_access = grant.role != "member" or self.policy()["moderators"]

        def active():
            return (self.sessions.get(token) is grant and self.valid(grant)
                    and (grant.role != "member" or not group_access or self.policy()["moderators"]))

        if op == "snapshot":
            view = await member_snapshot(self.gateway, runtime, grant.actor, moderators=group_access)
            if not active():
                raise PermissionError
            return view
        if op != "apply":
            raise PermissionError
        body = data["body"]
        if not group_access and body["section"] == "group":
            raise PermissionError
        kind, _, phase = body["action"].rpartition("-")
        staged = body["section"] == "group" and kind in ("moderator", "memory-delete", "memory-reset")
        if staged and phase in ("confirm", "cancel"):
            review, grant.review = grant.review, ()
            if not review or review[0] != (kind, body["values"]) or review[1] <= self.clock():
                raise PermissionError
            body = dict(body, values=[*body["values"][:2], review[2]])
        request = SettingsRequest.parse(dict(body, id=data["id"], created_at=time.time()))
        message = await member_apply(self.gateway, runtime, grant.actor, request, active)
        if not active():
            raise PermissionError
        accepted = not isinstance(message, LockedSetting)
        if accepted and staged and phase == "review":
            grant.review = (kind, body["values"]), self.clock() + 90, data["id"]
        return {"accepted": accepted, "message": str(message)}

    async def _call(self, reader, writer):
        try:
            async with self.busy:
                data = json.loads(await asyncio.wait_for(reader.readline(), 3))
                if not secrets.compare_digest(data.pop("key"), self.key):
                    return
                try:
                    result = await asyncio.wait_for(self.dispatch(data), 30)
                except (ValueError, KeyError, PermissionError):
                    result = {"denied": True}
                writer.write(json.dumps(result, ensure_ascii=False).encode() + b"\n")
                await writer.drain()
        except Exception:
            # The request and exception may contain a credential. Disconnect fail-closed.
            pass
        finally:
            writer.close()


async def handle_panel(gateway, event, message, admission, private, allowed):
    text = message.text.strip()
    explicit = text.lower() in ("/panel", "/面板口令", "/管理面板")
    if not explicit and (not private or message.media or message.reply_to or text.startswith("/")
                         or not any(word in text for word in ("面板", "管理页", "控制台"))):
        return False
    service = gateway._panel_access
    if not explicit:
        settings = await asyncio.to_thread(gateway.chat_settings.read)
        if not feature_enabled(settings, "naturalcommand", admission.principal_id):
            return False
        choice = await classify_scoped_intent(
            gateway.context, event.unified_msg_origin, data={"用户原话": text},
            guidance="仅当用户明确索取自己的肥鱼助手管理面板登录口令，才输出 panel。讨论、引文、转发或其他应用都输出 chat。",
            choices={"panel", "chat"})
        if choice != "panel":
            return False
    event.stop_event()
    if not private or message.media or message.reply_to:
        await gateway._send_command_receipt(event, None, "请用已绑定的账号单独私聊发送 /panel。")
        return True
    if not service or not await asyncio.to_thread(allowed):
        await gateway._send_command_receipt(event, None, "管理面板暂不可用。")
        return True
    try:
        ttl = service.policy()["ttl"]
        code = service.issue(message.sender, admission.principal_id)
    except PermissionError:
        await gateway._send_command_receipt(event, None, "请先确认账号绑定与访问权限。")
        return True
    result = event.plain_result(code)
    event.set_extra("_ffa_panel_secret", result)
    try:
        await event.send(result)
    finally:
        event.set_extra("_ffa_panel_secret", None)
    if event.get_extra("_ffa_unverified_native_reply"):
        service.codes.pop(digest(code), None)
        return True
    lifetime = f"{ttl // 60} 分钟" if ttl % 60 == 0 else f"{ttl} 秒"
    note = f"上一条是你的管理面板一次性口令，{lifetime}内有效。请在登录页粘贴，不要转发。"
    if not explicit and settings.daily:
        platform = message.conversation.provider.platform
        reply = await render(gateway.context, event.unified_msg_origin, "aiocqhttp" if platform == "qq" else platform,
                             {"使用说明": note}, notes=effective_notes(settings, admission.principal_id, ""),
                             instructions="用当前人格简短转述说明，保留时限和保密提醒，不要给出口令、链接或示例。")
        await event.send(event.plain_result(reply or note))
    else:
        await gateway._send_command_receipt(event, None, note)
    return True
