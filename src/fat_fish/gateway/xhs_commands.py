"""XHS owner command routing and lifecycle. No SDK import during Core startup."""
import asyncio
import base64
import json
import logging
import tempfile
import time

from fat_fish.commands.xhs_help import xhs_help
from fat_fish.communication.model import ChatKind, Media, Outgoing
from fat_fish.core.identity import Role
from fat_fish.external_platform.xhs_auth import Session, Unavailable, save_private
from fat_fish.external_platform.xhs_browser import BrowserReader, configured_browser
from fat_fish.external_platform.xhs_client import XhsClient, interpreter, pause_reason, run_request

logger = logging.getLogger(__name__)


class XhsRuntime:
    def __init__(self, gateway):
        self.gateway = gateway
        self.root = gateway.path.with_name("xhs")
        self.browser = configured_browser(self.root)
        self.login = self.runner = self.chat_runner = None
        self._dm_tasks = set()
        self.notice = ""
        self.lock = asyncio.Lock()
        self.requests = asyncio.Lock()
        self._targets = {}
        self._authors = {}

    def enabled(self):
        return not self.gateway._stopping and not (self.root / "disabled").exists()

    def start(self):
        if not self.enabled():
            return
        if self.browser:
            if Session(self.root).expected:
                if not self.runner or self.runner.done():
                    self.runner = asyncio.create_task(self._schedule_browser())
                if not self.chat_runner or self.chat_runner.done():
                    self.chat_runner = asyncio.create_task(self._schedule_chat())
            return
        if Session(self.root).path.is_file() and (not self.runner or self.runner.done()):
            self.runner = asyncio.create_task(self._schedule())

    async def _schedule_browser(self):
        from fat_fish.external_platform.xhs_browser_interaction import BrowserInteractionClient
        from .xhs_interaction import run_automatic
        from .xhs_explore import tick

        expected = Session(self.root).expected

        async def authorize():
            return self.enabled() and bool(expected)

        while await authorize():
            try:
                if (self.root / "verification-required").exists():
                    break
                inter = BrowserInteractionClient(self.browser, authorize, self.root, expected,
                                                 targets=self._targets, authors=self._authors)
                await run_automatic(self.gateway, inter, authorize)
            except Exception as exc:
                logger.warning("XHS browser run_automatic stopped for this cycle (%s: %s)", type(exc).__name__, str(exc)[:120])
            try:
                if (self.root / "verification-required").exists():
                    break
                reader = BrowserReader(self.browser, authorize, self.root, expected,
                                       targets=self._targets, authors=self._authors)
                await tick(self.gateway, reader, authorize)
            except Exception as exc:
                logger.warning("XHS browser tick stopped for this cycle (%s: %s)", type(exc).__name__, str(exc)[:120])
            await asyncio.sleep(300)

    async def _schedule_chat(self):
        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
        from fat_fish.external_platform.xhs_chat import XhsChatStore
        from fat_fish.external_platform.xhs_chat_transport import XhsChatProvider

        expected = Session(self.root).expected
        logger.info("XHS chat poller started")

        async def authorize():
            return self.enabled() and bool(expected)

        provider = XhsChatProvider(self.browser, authorize, self.root, expected)
        comm = self.gateway.communication()
        if provider.address not in comm.connections:
            comm.register(provider)
        await comm.enable(provider.address)

        while await authorize():
            try:
                if (self.root / "verification-required").exists():
                    break
                chat_store = XhsChatStore(self.root / expected / "xhs-chat.sqlite3", expected)
                if not chat_store.settings().enabled:
                    await asyncio.sleep(30)
                    continue
                result = await provider.sync_unread_messages()
                for item in result.get("fresh") or []:
                    item_kind = item.get("kind")
                    if item_kind not in ("private", "group"):
                        continue
                    sender = item.get("sender_id") or ""
                    conv_id = item.get("conv_id") or sender
                    text = (item.get("text") or "").strip()
                    if not sender or not conv_id or not text:
                        continue
                    addr = ProviderId("xhs", "xhs")
                    if item_kind == "private":
                        is_bind = text.startswith("/link ") or text.startswith("/xhs bind link ")
                        if chat_store.get_access(sender) == "deny" and not is_bind:
                            logger.info("XHS DM denied peer=%s store_id=%s", sender[-6:], item.get("store_id"))
                            continue
                        if not is_bind and not provider.is_following(sender) and not chat_store.is_dm_allowed(sender):
                            logger.info("XHS DM ignored unauthorized peer=%s store_id=%s", sender[-6:], item.get("store_id"))
                            continue
                        conv = Conversation(addr, expected, ChatKind.PRIVATE, sender, "dm")
                        mentions = ()
                    else:
                        conv = Conversation(addr, expected, ChatKind.GROUP, conv_id, conv_id)
                        mentions = tuple(item.get("mentions") or ())
                    msg_event = MessageEvent(
                        conversation=conv,
                        sender=Account(addr, sender),
                        message_id=str(item.get("msg_id") or f"xhs-{item.get('store_id')}"),
                        timestamp=time.time(),
                        text=text,
                        mentions=mentions,
                        reply_to=item.get("reply_to"),
                        quoted_sender=item.get("quoted_sender"),
                    )
                    task = asyncio.create_task(self.gateway._dispatch_xhs_chat(
                        msg_event, provider,
                        note_link=item.get("note_link"),
                        note_title=item.get("note_title") or None,
                        image_urls=item.get("image_urls") or (),
                        voice_url=item.get("voice_url"),
                        reply_to=item.get("reply_to"),
                        quoted_sender=item.get("quoted_sender"),
                        quote_text=item.get("quote_text"),
                    ))
                    self._dm_tasks.add(task)
                    task.add_done_callback(self._dm_tasks.discard)
                    logger.info("XHS %s dispatched to Chat Core conv=%s store_id=%s", item_kind, conv_id[-6:], item.get("store_id"))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("XHS browser chat poll error (%s)", type(exc).__name__)
            await asyncio.sleep(5)

    async def stop(self):
        running = [task for task in (self.login, self.runner, self.chat_runner, *self._dm_tasks) if task and not task.done()]
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)
        self.login = self.runner = self.chat_runner = None
        self._dm_tasks.clear()
        if self.browser:
            await self.browser.stop()

    async def _schedule(self):
        from .xhs_interaction import run_automatic
        from .xhs_explore import tick

        async def authorize():
            return self.enabled() and Session(self.root).path.is_file()

        while await authorize():
            for action in (run_automatic, tick):
                try:
                    if (self.root / "verification-required").exists():
                        break
                    client = XhsClient(self.root, authorize, self.requests)
                    await action(self.gateway, client, authorize)
                except Exception as exc:
                    logger.warning("XHS %s stopped for this cycle (%s)", action.__name__, type(exc).__name__)
            await asyncio.sleep(300)

    async def _poll(self, challenge, owner):
        self.notice = "等待扫码确认"
        try:
            while time.monotonic() < challenge["expires"] and owner() and self.enabled():
                await asyncio.sleep(3)
                if not owner() or not self.enabled():
                    break
                async with self.requests:
                    if not owner() or not self.enabled() or time.monotonic() >= challenge["expires"]:
                        break
                    result = await run_request(self.root, dict(
                        command="poll", challenge=challenge, account=Session(self.root).expected))
                challenge = result["challenge"]
                if not owner() or not self.enabled():
                    break
                if result["state"]:
                    save_private(Session(self.root).path, json.dumps(result["state"]).encode())
                    (self.root / "verification-required").unlink(missing_ok=True)
                    self.notice = "扫码完成，已核验账号"
                    self.start()
                    return
            self.notice = "扫码已过期或授权已变化"
        except Unavailable as exc:
            self.notice = str(exc)
        except (OSError, ValueError, KeyError, TypeError):
            self.notice = "登录未完成，请检查平台提示"

    async def begin(self, runtime, message, owner):
        if self.login and not self.login.done():
            return "正在等待扫码，请勿重复发起。"
        async with self.requests:
            if not owner() or not self.enabled():
                raise PermissionError
            challenge, encoded = await run_request(
                self.root, dict(command="begin", account=Session(self.root).expected))
        with tempfile.TemporaryDirectory(dir=self.root) as tmp:
            path = Path(tmp) / "login.png"
            path.write_bytes(base64.b64decode(encoded, validate=True))
            out = Outgoing("使用小红书 BOT 扫码，二维码只供本人使用。", (
                Media("image", str(path), "image/png", path.name),))
            if not owner() or not await runtime.send(
                    message.sender, message.conversation, out, "xhs-login:" + message.event_id, recheck=owner):
                return "当前会话无法安全送达登录码。"
        self.login = asyncio.create_task(self._poll(challenge, owner))
        return "扫码后用 /xhs account verify 检查结果。"

    async def dispatch(self, runtime, message, admission, words, event):
        principal = admission.principal_id

        def owner():
            current = runtime.authorize(message)
            return (message.conversation.kind is ChatKind.PRIVATE and current is not None
                    and current.role == Role.OWNER and current.principal_id == principal)

        async def authorize():
            return self.enabled() and owner()

        if not owner():
            raise PermissionError
        action = words[1] if len(words) > 1 else "status"
        if action == "help":
            return xhs_help(words[2] if len(words) > 2 else "")
        if len(words) == 3 and words[2].lower() == "help":
            return xhs_help(action)
        args = " ".join(words[1:])
        if action == "publish" and message.text.strip().startswith("/xhs publish "):
            args = message.text.strip()[5:]
        if action == "login-status":
            action = "verify"
            args = "verify"
        elif action == "creator":
            action = "author"
            args = "author " + " ".join(words[2:])
        elif action == "results":
            if len(words) == 2 or (len(words) == 3 and words[2] == "next"):
                action = "next"
                args = "next"
            else:
                return xhs_help("search")
        elif action == "account":
            if len(words) > 3 or len(words) == 3 and words[2] not in ("login", "logout", "status", "verify"):
                return xhs_help("account")
            action = words[2] if len(words) == 3 else "status"
        elif action in ("enable", "disable", "logout", "login", "confirm", "cancel") and len(words) != 2:
            return xhs_help()
        session = Session(self.root)
        if self.browser:
            slow_actions = {
                "search", "feed", "author", "next", "read", "deep", "image", "comments",
                "explore", "recommend", "share", "verify", "comment", "like", "favorite",
                "publish", "schedule", "reply-auto",
            }
            use_progress = (
                event is not None and action != "shared"
                and (action in slow_actions
                     or (action == "interact" and words[2:3] in (["poll"], ["run"]))
                     or (action == "chat" and words[2:3] in (["sync"], ["send"])))
            )
            progress_fn = None
            finish_fn = None
            if use_progress:
                try:
                    from fat_fish.integrations.web_chat import finish_web_progress, start_web_progress
                    labels = {
                        "search": "正在搜索小红书笔记，完成后会发送结果。",
                        "feed": "正在加载小红书首页推荐，完成后会发送结果。",
                        "author": "正在查看作者的公开笔记，完成后会发送结果。",
                        "next": "正在加载下一页候选，完成后会发送结果。",
                        "read": "正在读取小红书笔记，完成后会发送结果。",
                        "deep": "正在深读小红书笔记，完成后会发送结果。",
                        "image": "正在查看小红书笔记图片，完成后会发送结果。",
                        "comments": "正在加载小红书评论，完成后会发送结果。",
                        "explore": "正在执行小红书自主探索，完成后会发送结果。",
                        "recommend": "正在生成小红书推荐，完成后会发送结果。",
                        "share": "正在核验并分享小红书推荐，完成后会发送结果。",
                        "verify": "正在核验小红书登录状态，完成后会发送结果。",
                        "comment": "正在处理小红书评论，完成后会发送结果。",
                        "like": "正在处理小红书点赞，完成后会发送结果。",
                        "favorite": "正在处理小红书收藏，完成后会发送结果。",
                        "publish": "正在处理小红书发布，完成后会发送结果。",
                        "chat": "正在同步或发送小红书私信，完成后会发送结果。",
                        "interact": "正在检查小红书评论和 @ 通知，完成后会发送结果。",
                        "reply-auto": "正在检查小红书评论和 @ 通知，完成后会发送结果。",
                    }
                    start_web_progress(event, activity="xhs", system_message=labels.get(action, "正在处理小红书请求，完成后会发送结果。"))
                    finish_fn = finish_web_progress
                except Exception:
                    finish_fn = None
            try:
                return await self._dispatch_browser_body(runtime, message, principal, action, args, words, session, owner, authorize, event)
            finally:
                if finish_fn is not None:
                    await finish_fn(event)
        if action == "runtime" and args not in ("runtime", "runtime status"):
            from .xhs_maintenance import maintain
            return await maintain(self, args.partition(" ")[2], owner)
        if action in ("runtime", "status", "capabilities"):
            installed = interpreter(self.root).is_file()
            bound = session.path.is_file()
            return ("小红书" + ("已启用" if self.enabled() else "已停用")
                    + ("，已找到组件" if installed else "，组件未安装")
                    + ("，有本地登录态，请用 /xhs account verify 核验" if bound else "，未登录")
                    + "。\n" + (pause_reason(self.root) or self.notice)
                    + "\n图文、互动需分别核验。结构化 @点点、原创和 AI 声明当前不可用。")
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        if action in ("enable", "disable", "logout", "login"):
            async with self.lock:
                if not owner():
                    raise PermissionError
                if action == "disable":
                    save_private(self.root / "disabled", b"1")
                    await self.stop()
                    return "小红书已停用。"
                if action == "logout":
                    await self.stop()
                    session.logout()
                    self.notice = ""
                    return "已清除本机小红书登录态。"
                if action == "enable":
                    (self.root / "disabled").unlink(missing_ok=True)
                    self.start()
                    return "已启用小红书。"
                if self.enabled():
                    return await self.begin(runtime, message, owner)
        if not self.enabled():
            return "小红书已停用。"
        client = XhsClient(self.root, authorize, self.requests)
        if action == "task":
            from .xhs_maintenance import task_command
            result = await asyncio.to_thread(task_command, client, principal, message, words[2:])
            if isinstance(result, str):
                return result
            action, args = result
        if action == "verify":
            await client.request("verify")
            return "小红书账号已核验，尾号 " + client.account[-4:]
        if action in ("search", "next", "author", "feed", "comments", "deep", "read", "image"):
            from .xhs_read import handle_read
            return await handle_read(self.gateway, client, message, principal, args, owner)
        if action in ("publish", "confirm", "cancel"):
            from .xhs_publication import handle_publication as handler
        elif action in ("interact", "outsource", "comment", "like", "favorite", "block"):
            from .xhs_interaction import handle_interaction as handler
        elif action in ("explore", "interest", "recommend", "share", "policy", "daily-recommendation"):
            from .xhs_explore import handle_explore as handler
        else:
            return xhs_help()
        return await handler(self.gateway, message, principal, args, client, client.account, client.root,
                             runtime=runtime, event=event)

    async def _handle_chat_command(self, action, subargs, principal, account, authorize):
        from fat_fish.external_platform.xhs_chat import XhsChatStore
        from fat_fish.external_platform.xhs_chat_transport import XhsChatProvider

        store = XhsChatStore(self.root / account / "xhs-chat.sqlite3", account)
        if action == "bind":
            verb = subargs[0] if subargs else "status"
            if verb == "status":
                rows = store.bindings(principal)
                return "小红书绑定：" + ("、".join(r["target_id"][-6:] for r in rows) if rows else "未绑定")
            if verb == "invite" and len(subargs) == 2:
                code, _ = store.create_invite(principal, subargs[1])
                return f"请在 300 秒内用目标小红书账号向肥鱼助手私信绑定码：/xhs bind link {code}"
            if verb == "link" and len(subargs) == 2:
                linked = store.verify_link(account, subargs[1])
                return "已完成小红书账号绑定。" if linked else "绑定码无效或已过期。"
            if verb == "cancel":
                return "已取消待绑定挑战。" if store.cancel_invite(principal) else "当前没有待取消的绑定挑战。"
            if verb == "unlink":
                return "已解除小红书账号绑定。" if store.unlink(principal) else "当前没有已绑定的小红书账号。"
            return xhs_help("bind")
        if action == "group":
            return (
                "小红书群聊已接入统一对话核心与群管理，不再维护单独白名单。\n"
                "请直接使用通用指令：/whitelist add [群ID]、/groupmode、/groupsettings 与 /groupmemory。"
            )
        verb = subargs[0] if subargs else "status"
        if verb == "status":
            cfg = store.settings()
            return (f"小红书聊天：{'开启' if cfg.enabled else '关闭'} · 同步方式 {cfg.mode}。\n"
                    "当前支持私信收发与群聊会话同步。")
        if verb == "send" and len(subargs) >= 3:
            if not store.settings().enabled:
                return "小红书聊天当前已关闭，请先发送 /xhs chat on。"
            target_id = subargs[1]
            body = " ".join(subargs[2:]).strip()
            provider = XhsChatProvider(self.browser, authorize, self.root, account)
            receipt = await provider.send_text(target_id, body, kind="private")
            return "小红书私信已发送。" if receipt.get("verified") or receipt.get("cleared") else "小红书私信发送未确认。"
        if verb in ("on", "off"):
            cfg = store.update_settings(enabled=verb == "on")
            if cfg.enabled:
                self.start()
            return f"小红书聊天已{'开启' if cfg.enabled else '关闭'}。"
        if verb == "mode" and len(subargs) == 2 and subargs[1] in ("auto", "poll"):
            cfg = store.update_settings(mode=subargs[1])
            return f"小红书聊天同步模式已设为 {cfg.mode}。"
        if verb == "access" and len(subargs) in (2, 3):
            if len(subargs) == 2:
                return f"账号 {subargs[1][-6:]} 私聊准入：{store.get_access(subargs[1])}"
            state = store.set_access(subargs[1], subargs[2])
            return f"账号 {subargs[1][-6:]} 私聊准入已设为 {state}。"
        if verb == "sync":
            self.start()
            provider = XhsChatProvider(self.browser, authorize, self.root, account)
            summary = await provider.sync_conversations()
            unread_dm = len((summary.get("unread") or {}).get("user_chat_unread_counts") or {})
            unread_grp = len((summary.get("unread") or {}).get("group_chat_unread_counts") or {})
            return f"已同步小红书会话：私聊 {len(summary['private'])}（未读 {unread_dm}），群聊 {len(summary['group'])}（未读 {unread_grp}）。"
        return xhs_help("chat")

    async def _dispatch_browser_body(self, runtime, message, principal, action, args, words, session, owner, authorize, event):
        if action == "disable":
            save_private(self.root / "disabled", b"1")
            await self.stop()
            return "小红书已停用。"
        if action == "enable":
            (self.root / "disabled").unlink(missing_ok=True)
            self.start()
            return "已启用小红书。"
        if action in ("status", "runtime", "capabilities"):
            state = "已启用" if self.enabled() else "已停用"
            bound = "已绑定账号" if session.expected else "尚未配置账号"
            return (
                f"小红书{state}（{bound}）。\n"
                "当前支持：账号核验、搜索、首页推荐、作者笔记、正文与评论阅读、公开图文深读、指定图片细节、"
                "转发卡片自然聊天与跨平台公开记忆、点赞收藏、评论与父评回复、自主探索推荐以及私信收发与群聊同步。\n"
                "当前限制：图文发布提交、结构化 @点点、原创与 AI 声明暂不可用。"
            )
        if action == "login":
            await self.browser.stop()
            return "请在运行本实例的设备上打开小红书官方页面扫码登录，完成后发送 /xhs login-status 核验。"
        if action == "logout":
            await self.browser.stop()
            return "请在运行本实例的设备上从小红书官方页面退出登录。"
        trusted = action == "comment" and len(words) > 3 and words[2] == "candidates"
        if not await authorize():
            return "小红书已停用。"
        if not trusted and action not in (
            "verify", "read", "comments", "deep", "image", "shared",
            "search", "feed", "author", "next",
            "explore", "schedule", "interest", "recommend", "share", "policy", "daily-recommendation",
            "publish", "confirm", "cancel",
            "interact", "reply-policy", "reply-auto", "comment", "like", "favorite", "block",
            "bind", "chat", "group",
        ):
            return "这项操作当前尚未开放。"
        if not session.expected:
            return "请先完成小红书账号配置。"
        if action == "verify":
            await self.browser.run(authorize, expected=session.expected)
            return "小红书账号已核验，登录状态正常。"
        if action in ("bind", "chat", "group"):
            return await self._handle_chat_command(action, words[2:], principal, session.expected, authorize)
        if action in ("publish", "confirm", "cancel"):
            from fat_fish.external_platform.xhs_browser_publication import BrowserPublisher
            from .xhs_publication import handle_publication
            client = BrowserPublisher(self.browser, authorize, self.root, session.expected)
            return await handle_publication(self.gateway, message, principal, args, client, client.account,
                                            client.root, runtime=runtime, event=event)
        if action in ("interact", "reply-policy", "reply-auto", "comment", "like", "favorite", "block") and not trusted:
            from fat_fish.external_platform.xhs_browser_interaction import BrowserInteractionClient
            from .xhs_interaction import handle_interaction
            client = BrowserInteractionClient(self.browser, authorize, self.root, session.expected,
                                              targets=self._targets, authors=self._authors)
            return await handle_interaction(self.gateway, message, principal, args, client, client.account,
                                            client.root, runtime=runtime, event=event)
        if action in ("explore", "schedule", "interest", "recommend", "share", "policy", "daily-recommendation"):
            from .xhs_explore import handle_explore
            client = BrowserReader(self.browser, authorize, self.root, session.expected,
                                   targets=self._targets, authors=self._authors)
            return await handle_explore(self.gateway, message, principal, args, client, client.account,
                                        client.root, runtime=runtime, event=event)
        from .xhs_read import comment_lines, describe_note, handle_read, related_share
        client = BrowserReader(self.browser, authorize, self.root, session.expected,
                               targets=self._targets, authors=self._authors)
        if trusted:
            from fat_fish.external_platform.xhs_interaction_transport import _evidence
            _, loaded = await client.comments(" ".join(words[3:]))
            evidence, _ = _evidence(client.account, loaded["note_card"], loaded["comments"])
            labels = {"own_note": "自有笔记评论", "direct": "直接回复", "mention": "原生提及"}
            candidates = []
            for cid in evidence.detail.comments:
                relation = evidence.detail.relation(cid, client.account, verified_mentions=evidence.mentions)
                if relation:
                    candidates.append(f"{labels[relation]} {cid}")
            if not await authorize():
                raise PermissionError
            return "\n".join(candidates[:20]) or "已加载评论中没有可核实的可信互动候选。"
        if action == "shared":
            source = args.partition(" ")[2]
            card_title = event.get_extra("_ffa_xhs_card_title") if event is not None else None
            m_id = source.rstrip("/").split("/")[-1].split("?")[0]
            tried_resolve = False
            resolved_tok = None
            if (card_title and "xsec_token=" not in source
                    and m_id not in client._targets and hasattr(client, "resolve_missing_token")):
                tried_resolve = True
                fast_tok = await client.resolve_missing_token(m_id, card_title)
                if fast_tok is not None:
                    source = fast_tok.note
                    resolved_tok = fast_tok
                    logger.info("XHS resolved missing xsec_token via title search note_suffix=%s", fast_tok.note[-6:])
            try:
                if "xsec_token=" not in source and m_id not in client._targets and tried_resolve and resolved_tok is None:
                    raise Unavailable("Missing xsec_token after title search")
                ident, loaded = await client.comments(source, public_evidence=True)
                note = describe_note(loaded["note_card"])
                excerpt = "\n".join(label for _, label in list(comment_lines(loaded, ident))[:5])
            except (Unavailable, ValueError, LookupError, TypeError):
                if not tried_resolve and card_title and hasattr(client, "resolve_missing_token"):
                    tried_resolve = True
                    resolved_tok = await client.resolve_missing_token(m_id, card_title)
                if resolved_tok is not None:
                    try:
                        ident, loaded = await client.comments(resolved_tok.note, public_evidence=True)
                        note = describe_note(loaded["note_card"])
                        excerpt = "\n".join(label for _, label in list(comment_lines(loaded, ident))[:5])
                    except (Unavailable, ValueError, LookupError, TypeError):
                        note = await handle_read(self.gateway, client, message, principal, "read " + resolved_tok.note, owner)
                        excerpt = "未取得评论证据"
                        loaded = None
                elif "xsec_token=" not in source and m_id not in client._targets:
                    note = f"小红书笔记（{card_title or '未取得标题'}）暂无法直接读取公开正文，请转发带链接的小红书分享或直接发送网页链接。"
                    excerpt = "未取得评论证据"
                    loaded = None
                else:
                    note = await handle_read(self.gateway, client, message, principal, "read " + source, owner)
                    excerpt = "未取得评论证据"
                    loaded = None
            related = ""
            if loaded and loaded["note_card"]["public_verified"]:
                card = loaded["note_card"]
                related = await related_share(self.gateway, client, card)
                try:
                    await self.gateway.memory_bridge.xhs_read_completed(
                        message, principal, message.event_id, ident,
                        card.get("title") or "无标题", card["desc"][:1200],
                        public_verified=True, authorize=authorize,
                    )
                except (OSError, RuntimeError, ValueError):
                    pass
            if not await authorize():
                raise PermissionError
            return note + "\n已加载的评论节选\n" + (excerpt or "暂无可核实评论") + related
        if action == "comments":
            parts = words[2:]
            pages = 1
            if len(parts) >= 2 and parts[-1].isdigit():
                pages = max(1, min(int(parts[-1]), 5))
                parts = parts[:-1]
            note, loaded = await client.comments(" ".join(parts), pages=pages)
            lines = [f"{ident} {label}" for ident, label in comment_lines(loaded, note)]
            return ("\n".join(lines) or "当前页面无已核实的评论。") + f"\n仅显示已加载的评论（已滚动 {pages} 屏）。"
        return await handle_read(self.gateway, client, message, principal, args, owner)


def _is_readonly_management_xhs(words):
    if len(words) < 2:
        return True
    action = words[1]
    if action in ("status", "capabilities", "help", "verify", "login-status", "search", "feed", "author", "creator", "results", "read", "deep", "image", "comments", "recommend"):
        return True
    if action in ("explore", "interact", "policy") and len(words) == 3 and words[2] == "status":
        return True
    if action == "reply-policy" and len(words) == 2:
        return True
    if action == "comment" and len(words) == 3 and words[2] == "candidates":
        return True
    return False


async def xhs_command(self, runtime, message, admission, words, event):
    from .management_event import _ManagementEvent
    if (message.conversation.kind is not ChatKind.PRIVATE
            or admission.role != Role.OWNER
            or (isinstance(event, _ManagementEvent) and not _is_readonly_management_xhs(words))):
        return "小红书操作仅接受主人在已认证私聊发送的 /xhs 指令。"
    try:
        return await self.xhs.dispatch(runtime, message, admission, words, event)
    except Unavailable as exc:
        return str(exc)
    except PermissionError:
        return "授权已变化或操作受限。"
    except (ValueError, TypeError, KeyError, IndexError):
        return "参数或平台返回的内容无法核验，请查看 /xhs help。"
    except Exception as exc:
        logger.warning("XHS command unavailable (%s)", type(exc).__name__)
        return "小红书操作未确认。写入前请先对账，避免重复发送。"
