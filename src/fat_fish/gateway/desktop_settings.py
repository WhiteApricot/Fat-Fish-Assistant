"""Trusted desktop settings requests and public status projection."""
import asyncio
from dataclasses import replace
import logging
import os
import time

from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, key
from fat_fish.core.identity import Role
from fat_fish.gateway.management_event import DesktopSettingEvent
from fat_fish.permissions.service import Admission as ChatAdmission
from fat_fish.persona.chat_settings import LockedSetting


logger = logging.getLogger(__name__)



async def settings_owner_source(self, runtime, event_id, *, wait_for_refresh=True):
    account = await asyncio.to_thread(runtime.identities.owner_account)
    if account is None:
        return None
    principal = await asyncio.to_thread(runtime.identities.principal_id, account)
    latest = self._desktop_bili_owner_message
    if latest is not None:
        current = await asyncio.to_thread(runtime.authorize, latest)
        if current and current.role == Role.OWNER and current.principal_id == principal:
            return replace(latest, message_id=event_id, text="", media=()), current
    qq_accounts = []
    for address, slot in tuple(runtime.connections.items()):
        if address.platform == "qq" and slot.enabled:
            peers = await asyncio.to_thread(runtime.identities.accounts_for, principal, address)
            qq_accounts.extend((peer, slot) for peer in peers)
    if len(qq_accounts) != 1:
        return None
    peer, slot = qq_accounts[0]
    room = Conversation(peer.provider, slot.provider.bot, ChatKind.PRIVATE, peer.subject, peer.subject)
    source = MessageEvent(room, peer, event_id, 0, "")
    current = await asyncio.to_thread(runtime.authorize, source)
    if current is None:
        refresh = getattr(slot.provider, "refresh_delivery_access", None)
        now = time.monotonic()
        if (refresh is not None and now >= self._desktop_bili_native_probe
                and (self._desktop_owner_refresh is None or self._desktop_owner_refresh.done())):
            self._desktop_bili_native_probe = now + 60

            async def refresh_owner():
                try:
                    if await runtime.ready_for_push(room):
                        await asyncio.wait_for(refresh(peer, room, runtime.identities), timeout=4)
                except (LookupError, OSError, RuntimeError, ValueError):
                    pass

            self._desktop_owner_refresh = asyncio.create_task(refresh_owner())
        if not wait_for_refresh or self._desktop_owner_refresh is None:
            return None
        await asyncio.shield(self._desktop_owner_refresh)
        current = await asyncio.to_thread(runtime.authorize, source)
    if current and current.role == Role.OWNER and current.principal_id == principal:
        return source, current
    return None


def desktop_bili_values(self, principal, store):
    from fat_fish.external_platform.dsh_bili_settings import desktop_values
    from fat_fish.external_platform.interaction_settings import InteractionSettings
    from fat_fish.external_platform.policy import Admission
    from fat_fish.external_platform.publication import PublicationStore

    bot = os.getenv("FFA_BILI_BOT_UID")
    from fat_fish.persona.chat_settings import FEATURES, SHARED_ASSISTANT

    settings = self.chat_settings.read()
    interests = settings.get("external_interests", {})
    assistant = interests.get("bot", {})
    interaction = InteractionSettings(self.path.with_name("ffa-external-policy.db"))
    publication = PublicationStore(self.path.with_name("ffa-external-operations.db"))
    values = desktop_values(
        interests={"mine": interests.get("user", {}).get(principal, {}),
                   "bot": assistant.get(SHARED_ASSISTANT, {})},
        interaction=interaction.apply(Admission(authenticated=True, owner=True)),
        exploration=store.plan(bot) if store and bot else None,
        owner_exploration=store.plan(bot, kind="owner") if store and bot else None,
        recommendation=store.recommendation_plans(principal).get(principal) if store else None,
        daily=publication.daily_policy(principal),
        now=store.clock() if store else time.time(),
    )
    runtime = self.communication()
    owner = runtime.identities.owner_account()
    from . import desktop_scope
    platforms = []
    tasks = []
    for address, slot in runtime.connections.copy().items():
        if owner and address.platform in {"qq", "lark"} and slot.enabled:
            scope, recent = desktop_scope.project(self, runtime, owner, principal, address, slot, settings)
            tasks.extend(recent)
            platforms.append({
                **scope,
                "key": key(address.platform, address.instance), "label": ("QQ" if address.platform == "qq" else "飞书") + " · " + address.instance,
                "blocked": [account.subject for account in runtime.identities.accounts_with_role(address, Role.BLOCKED)][:100],
            })
    values["reply-policy"] = interaction.replies()
    effective = settings.features()
    values["chat"] = {"platforms": platforms, "features": {name: effective.get(name) is True for name in FEATURES},
                      "persona": settings.get("global_persona_notes", "")}
    from . import desktop_work
    # The host mode may change between two mailbox snapshots. Keep the saved developer
    # preferences separate from daily mode's effective value, and never expose account IDs.
    values["chat"]["commands"] = {
        "global": settings.get("global_features", {}).get("naturalcommand") is True,
        "owner": settings.get("naturalcommand", {}).get(principal, True) is True,
    }
    length = settings.get("preferences", {}).get(principal)
    values["chat"].update(
        personal=length if length in ("简短", "标准", "详细") else "标准",
        ownerWeb=settings.get("webresearch", {}).get(principal, True) is True,
        ownerSources=settings.get("websearch_sources", {}).get(principal, True) is True,
    )
    values["chat"]["work"] = desktop_work.snapshot(self)
    values["chat"]["work"]["tasks"] = sorted(tasks, key=lambda row: row["created"], reverse=True)[:20]
    return values


def desktop_list_labels(self, runtime, values):
    cache = getattr(self, "_desktop_list_names", {})
    self._desktop_list_names = cache

    async def refresh(address, resolve, groups, accounts):
        try:
            found = await asyncio.wait_for(resolve(groups, accounts), 4)
            cache[address] = (groups, accounts, time.monotonic() + 120, *found)
        except (OSError, RuntimeError, ValueError, AttributeError, ImportError):
            old = cache.get(address, (None, None, 0, {}, {}))
            cache[address] = (groups, accounts, time.monotonic() + 30, *old[3:])
        finally:
            self._desktop_label_refresh.pop(address, None)

    for platform in values["chat"]["platforms"]:
        address = next((addr for addr in runtime.connections.copy()
                        if key(addr.platform, addr.instance) == platform["key"]), None)
        slot = runtime.connections.get(address)
        resolve = getattr(getattr(slot, "provider", None), "policy_labels", None)
        groups, accounts = tuple(row["id"] for row in platform["groups"]), tuple(platform["blocked"])
        names = cache.get(address, (None, None, 0, {}, {}))
        if (callable(resolve) and (groups or accounts) and address not in self._desktop_label_refresh
                and (names[:2] != (groups, accounts) or names[2] <= time.monotonic())):
            self._desktop_label_refresh[address] = asyncio.create_task(refresh(address, resolve, groups, accounts))
        for field, ids, labels in (("groups", groups, names[3]), ("blocked", accounts, names[4])):
            rows = platform[field] if field == "groups" else [{"id": ident} for ident in ids]
            for row in rows:
                row["name"] = " ".join(str(labels.get(row["id"], "")).split())[:80]
            platform[field] = rows


async def desktop_local_setting(self, runtime, request, account, principal, source):
    """Apply local preferences without requiring a chat platform to be online."""
    from types import SimpleNamespace

    from fat_fish.external_platform.interaction_settings import InteractionSettings
    from fat_fish.external_platform.policy import Admission as ExternalAdmission
    from fat_fish.persona.chat_settings import SHARED_ASSISTANT

    def still_owner():
        return (runtime.identities.owner_account() == account
                and runtime.identities.principal_id(account) == principal)

    command = request.command
    if request.section == "memory":
        from .desktop_memory import apply
        return await apply(self, request, account, principal, still_owner)
    if request.section in {"task", "group"}:
        from .desktop_scope import apply
        return await apply(self, runtime, request, principal, still_owner)
    if request.section == "platform-access":
        _, action, platform, kind, subject = command
        items = [(address, slot) for address, slot in runtime.connections.copy().items() if slot.enabled
                 and address.platform in {"qq", "lark"} and key(address.platform, address.instance) == platform]
        if len(items) != 1 or kind not in {"groups", "blocked"} or not await asyncio.to_thread(still_owner):
            raise PermissionError("Invalid desktop platform admission request")
        address, slot = items[0]
        if kind == "groups":
            room = Conversation(address, slot.provider.bot, ChatKind.GROUP, subject, subject)
            await asyncio.to_thread(runtime.identities.change_room_admission, account, room,
                                    grant=action == "add", desktop_owner=True)
        else:
            target = Account(address, subject)
            revision = await asyncio.to_thread(runtime.identities.authorization_revision)
            _, role = await asyncio.to_thread(runtime.identities.resolve_principal, target)
            if action == "add" and role != Role.BLOCKED:
                await asyncio.to_thread(runtime.identities.provision, account, target, Role.BLOCKED,
                                        expected=revision)
            elif action == "remove" and role == Role.BLOCKED:
                await asyncio.to_thread(runtime.identities.provision, account, target, Role.VISITOR,
                                        expected=revision)
        return "名单已更新。"
    if request.section == "chat" and command[0] == "work":
        from . import desktop_work
        return await asyncio.to_thread(desktop_work.apply, self, command, still_owner)
    if request.section == "chat":
        room = Conversation(account.provider, account.subject, ChatKind.PRIVATE, account.subject, account.subject)
        message = MessageEvent(room, account, request.request_id, 0, "/" + " ".join(command))
        result = await asyncio.to_thread(
            self.chat_settings.command, SimpleNamespace(set_extra=lambda *_: None), message,
            ChatAdmission(principal, Role.OWNER, "private"), runtime.permissions, still_owner,
        )
        if command[0] in {"naturalcommand", "webresearch", "personal"}:
            settings = await asyncio.to_thread(self.chat_settings.read)
            if not await asyncio.to_thread(still_owner):
                raise PermissionError("Desktop owner changed")
            if command[0] == "naturalcommand" and settings.daily:
                return LockedSetting("日常模式下自然语言指令始终开启，开发者模式的设置未更改。")
            if command[0] == "personal":
                if settings.get("preferences", {}).get(principal) != command[1]:
                    raise ValueError("Reply length not applied")
            else:
                if command[1] == "global":
                    applied = settings.features().get(command[0]) is True
                elif command[1] == "sources":
                    applied = settings.get("websearch_sources", {}).get(principal, True) is True
                else:
                    # A disabled global switch masks the private setting, even for an off request.
                    if settings.features().get(command[0]) is not True:
                        raise ValueError("Global feature disabled")
                    applied = settings.get(command[0], {}).get(principal, True) is True
                if applied != (command[-1] == "on"):
                    raise ValueError("Chat preference not applied")
        return result
    if request.section in {"bot", "mine"}:
        kind = "bot" if request.section == "bot" else "user"
        subject = (os.getenv("FFA_BILI_BOT_UID") or SHARED_ASSISTANT) if kind == "bot" else principal
        action = command[2] if len(command) >= 3 else "list"
        await asyncio.to_thread(
            self.chat_settings.configure_external_interest, kind, subject, action, " ".join(command[3:]),
            source=request.request_id, authorize=still_owner,
        )
        return "兴趣设置已保存。"
    if not await asyncio.to_thread(still_owner):
        raise PermissionError("The desktop owner changed")
    settings = InteractionSettings(self.path.with_name("ffa-external-policy.db"))
    if request.section == "reply-policy":
        await asyncio.to_thread(self._save_bili_reply_policy, settings, command[2:], authorize=still_owner)
        return "B 站自动回复策略已保存。"
    mode = command[-1] if len(command) == 2 else None
    mode = "restricted" if mode == "on" else mode
    origin = None
    if source:
        message, _ = source
        origin = {"room": message.conversation.storage_key, "sender": message.sender.subject,
                  "principal": principal, "since": int(time.time())}
    policy = await asyncio.to_thread(settings.apply, ExternalAdmission(authenticated=True, owner=True),
                                     mode, source=origin)
    return "B 站互动模式已设置为" + {"off": "禁用", "restricted": "受限", "full": "完全"}[policy.mode] + "。"


def desktop_health_snapshot(self, runtime):
    configured = self.registry.configured()
    active = [slot.provider for address, slot in runtime.connections.copy().items()
              if address.platform == "lark" and slot.enabled]
    feishu = "disabled"
    if any(address.platform == "lark" for address in configured):
        feishu = "offline"
        for provider in active:
            adapter = provider.context.platform_instance()
            if getattr(adapter, "bot_open_id", None) != provider.bot:
                continue
            if getattr(adapter, "connection_mode", "") == "webhook":
                feishu = "unknown"
            else:
                conn = getattr(getattr(adapter, "client", None), "_conn", None)
                if getattr(getattr(conn, "state", None), "name", None) == "OPEN":
                    feishu = "ready"
                    break

    dm = self._external_dm
    bili = "disabled"
    if dm:
        bili = "ready" if dm.last_verified_poll and time.monotonic() - dm.last_verified_poll <= max(
            60, dm.owner_poll_interval + dm.interval) else "unknown"
    elif os.getenv("FFA_BILI_BOT_UID"):
        bili = "unknown"
    reads = self._external_reads
    worker = getattr(getattr(reads, "scheduler", None), "executor", None)
    return {"pid": os.getpid(), "qq_configured": any(address.platform == "qq" for address in configured),
            "feishu": feishu, "bilibili": bili, "runtime": getattr(worker, "startup_readiness", "disabled"),
            "runtime_reason": getattr(worker, "startup_readiness_reason", "runtime_not_configured")}


async def desktop_bili_settings(self, mailbox):
    from types import SimpleNamespace

    runtime = self.communication()
    features = {
        key: os.getenv("FFA_BILI_ENABLE_" + suffix) == "1"
        for key, suffix in {
            "私信": "PRIVATE_CHAT", "公开评论": "COMMENT_PUBLICATION", "文字动态": "TEXT_PUBLICATION",
            "图文动态": "IMAGE_PUBLICATION", "编辑动态": "DYNAMIC_EDIT", "删除动态": "DYNAMIC_DELETE",
            "点赞": "LIKE_PUBLICATION", "收藏": "FAVORITE_PUBLICATION",
        }.items()
    }
    status_commands = {
        "interaction": ("interact",), "mine": ("interest", "mine"), "bot": ("interest", "bot"),
        "schedule": ("schedule",), "owner-exploration": ("schedule", "owner"),
        "daily-recommendation": ("daily-recommendation",), "recommend": ("recommend", "status"), "policy": ("policy",),
    }
    local_sections = {"chat", "bot", "mine", "interaction", "reply-policy", "platform-access", "task", "group", "memory"}
    next_status = 0
    while not self._stopping:
        try:
            request = await asyncio.to_thread(mailbox.claim)
            now = time.monotonic()
            if request or now >= next_status:
                source = await self._settings_owner_source(
                    runtime, request.request_id if request else "dsh-settings-status",
                    wait_for_refresh=bool(request and request.section not in local_sections))
                owner = await asyncio.to_thread(runtime.identities.owner_account)
                principal = await asyncio.to_thread(runtime.identities.principal_id, owner) if owner else None
                receipt, accepted = None, False
                outcome = DesktopSettingEvent()
                if request and principal is not None and request.section in local_sections:
                    try:
                        receipt = await self._desktop_local_setting(runtime, request, owner, principal, source)
                        accepted = not isinstance(receipt, LockedSetting)
                        outcome = DesktopSettingEvent(accepted, "applied" if accepted else "mode_locked")
                    except (ValueError, PermissionError):
                        receipt = "设置未保存。请检查账号是否已验证，以及当前权限或设置是否已变化。"
                        outcome.code = "not_authorized"
                elif request and source is not None:
                    message, admission = source
                    receipt = await self._bili_command(runtime, message, admission, ("/bili", *request.command),
                                                       outcome)
                    if request.action == "status" and outcome.code == "rejected":
                        outcome.code = "read"
                    accepted = outcome.applied or outcome.code == "read"
                elif request:
                    receipt = "没有可用的主人私聊。连接聊天平台后可设置需要发送回执的日程。"
                    outcome.code = "owner_conversation_unavailable"
                status = {}
                if source is None:
                    status["owner"] = ("主人私聊暂不可用。聊天设置仍可保存。" if principal else
                                       "请先配置肥鱼助手的主人身份。")
                else:
                    message, admission = source
                    for name, command in status_commands.items():
                        status[name] = await self._bili_command(runtime, message, admission, ("/bili", *command),
                                                                SimpleNamespace())
                store = self._external_reads.store if self._external_reads else None
                values = (await asyncio.to_thread(self._desktop_bili_values, principal, store)
                          if principal else None)
                if values:
                    self._desktop_list_labels(runtime, values)
                health = self._desktop_health_snapshot(runtime)
                if values:
                    work = values["chat"]["work"]
                    health.update(work=work.get("health", "disabled"), work_detail=work["status"])
                await asyncio.to_thread(mailbox.state, status, features, settings=values, health=health)
                if request:
                    await asyncio.to_thread(mailbox.finish, request, accepted, receipt or "设置请求已处理。",
                                            code=outcome.code, applied=outcome.applied)
                next_status = now + 10
        except Exception as exc:
            # A claimed mutation may already have committed. The next mailbox
            # pass reports it as unknown and refreshes state without replaying it.
            logger.info("FFA desktop Bilibili settings unavailable (%s)", type(exc).__name__)
            next_status = 0
            await asyncio.sleep(1)
        await asyncio.sleep(0.15)
