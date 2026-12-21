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
        self.login = self.runner = None
        self.notice = ""
        self.lock = asyncio.Lock()
        self.requests = asyncio.Lock()

    def enabled(self):
        return not self.gateway._stopping and not (self.root / "disabled").exists()

    def start(self):
        if not self.enabled():
            return
        if self.browser:
            if Session(self.root).expected and (not self.runner or self.runner.done()):
                self.runner = asyncio.create_task(self._schedule_browser())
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
                inter = BrowserInteractionClient(self.browser, authorize, self.root, expected)
                await run_automatic(self.gateway, inter, authorize)
            except Exception as exc:
                logger.warning("XHS browser run_automatic stopped for this cycle (%s)", type(exc).__name__)
            try:
                if (self.root / "verification-required").exists():
                    break
                reader = BrowserReader(self.browser, authorize, self.root, expected)
                await tick(self.gateway, reader, authorize)
            except Exception as exc:
                logger.warning("XHS browser tick stopped for this cycle (%s)", type(exc).__name__)
            try:
                from fat_fish.external_platform.xhs_chat import XhsChatStore
                from fat_fish.external_platform.xhs_chat_transport import XhsChatProvider
                chat_store = XhsChatStore(self.root / expected / "xhs-chat.sqlite3", expected)
                if chat_store.settings().enabled:
                    provider = XhsChatProvider(self.browser, authorize, self.root, expected)
                    await provider.sync_conversations()
            except Exception as exc:
                logger.warning("XHS browser chat sync stopped for this cycle (%s)", type(exc).__name__)
            await asyncio.sleep(300)

    async def stop(self):
        running = [task for task in (self.login, self.runner) if task and not task.done()]
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)
        self.login = self.runner = None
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
        args = " ".join(words[1:])
        if action == "publish" and message.text.strip().startswith("/xhs publish "):
            args = message.text.strip()[5:]
        if action == "account":
            if len(words) > 3 or len(words) == 3 and words[2] not in ("login", "logout", "status", "verify"):
                return xhs_help("account")
            action = words[2] if len(words) == 3 else "status"
        elif action in ("enable", "disable", "logout", "login", "confirm", "cancel") and len(words) != 2:
            return xhs_help()
        session = Session(self.root)
        if self.browser:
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
                mode = "有界面" if getattr(self.browser, "headless", True) is False else "无头"
                bound = "已配置 BOT ID" if session.expected else "未配置 FFA_XHS_BOT_ID"
                return (
                    f"小红书{state}，运行环境：Chromium 官方页面（{mode}，{bound}）。\n"
                    "可用能力：账号核验、搜索、首页流、作者页、正文、评论分页、公开图文深读、指定图号视觉分析、"
                    "转发卡片自然聊天与跨平台公开记忆、点赞收藏（幂等）、通知收取、受控评论与父评回复、"
                    "自主探索与推荐、聊天/绑定/群策略管理。\n"
                    "已知限制：受管 Chromium 创作者发布页暂未渲染发布控件，图文提交保持保护性停用；"
                    "结构化 @点点、原创与 AI 声明暂不可用。"
                )
            if action == "login":
                await self.browser.stop()
                return "请在部署机使用本实例的 chromium-profile 打开小红书官方页面并扫码，关闭窗口后使用 /xhs account verify。"
            if action == "logout":
                await self.browser.stop()
                return "请在部署机使用本实例的浏览器配置从小红书官方页面退出登录。"
            trusted = action == "comment" and len(words) > 3 and words[2] == "candidates"
            if not await authorize():
                return "小红书已停用。"
            if not trusted and action not in (
                "verify", "read", "comments", "deep", "image", "shared",
                "search", "feed", "author", "next",
                "explore", "interest", "recommend", "share", "policy", "daily-recommendation",
                "publish", "confirm", "cancel",
                "interact", "comment", "like", "favorite", "block",
                "bind", "chat", "group",
            ):
                return "这项操作尚未通过 Chromium 官方页面验收。"
            if not session.expected:
                return "请先在实例中设置 FFA_XHS_BOT_ID。"
            if action == "verify":
                await self.browser.run(authorize, expected=session.expected)
                return "小红书 BOT 身份已核验。"
            if action in ("bind", "chat", "group"):
                return await self._handle_chat_command(action, words[2:], principal, session.expected, authorize)
            if action in ("publish", "confirm", "cancel"):
                from fat_fish.external_platform.xhs_browser_publication import BrowserPublisher
                from .xhs_publication import handle_publication
                client = BrowserPublisher(self.browser, authorize, self.root, session.expected)
                return await handle_publication(self.gateway, message, principal, args, client, client.account,
                                                client.root, runtime=runtime, event=event)
            if action in ("interact", "comment", "like", "favorite", "block") and not trusted:
                from fat_fish.external_platform.xhs_browser_interaction import BrowserInteractionClient
                from .xhs_interaction import handle_interaction
                client = BrowserInteractionClient(self.browser, authorize, self.root, session.expected)
                return await handle_interaction(self.gateway, message, principal, args, client, client.account,
                                                client.root, runtime=runtime, event=event)
            if action in ("explore", "interest", "recommend", "share", "policy", "daily-recommendation"):
                from .xhs_explore import handle_explore
                client = BrowserReader(self.browser, authorize, self.root, session.expected)
                return await handle_explore(self.gateway, message, principal, args, client, client.account,
                                            client.root, runtime=runtime, event=event)
            from .xhs_read import comment_lines, describe_note, handle_read, related_share
            client = BrowserReader(self.browser, authorize, self.root, session.expected)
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
                try:
                    ident, loaded = await client.comments(source, public_evidence=True)
                    note = describe_note(loaded["note_card"])
                    excerpt = "\n".join(label for _, label in list(comment_lines(loaded, ident))[:5])
                except (Unavailable, ValueError, LookupError, TypeError):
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
            verb = subargs[0] if subargs else "list"
            if verb == "list":
                groups = store.list_groups()
                if not groups:
                    return "暂无小红书群白名单记录。"
                return "\n".join(f"{g.group_id} · {'允许' if g.allowed else '拒绝'} · {g.mode} · 记忆{'开' if g.memory else '关'}" for g in groups)
            if verb in ("allow", "deny") and len(subargs) == 2:
                rule = store.set_group_rule(subargs[1], allowed=verb == "allow")
                return f"群 {rule.group_id} 已{'加入白名单' if rule.allowed else '移出白名单'}。"
            if verb == "mode" and len(subargs) == 3:
                rule = store.set_group_rule(subargs[1], mode=subargs[2])
                return f"群 {rule.group_id} 模式已设为 {rule.mode}。"
            if verb in ("memory", "summary") and len(subargs) == 3 and subargs[2] in ("on", "off"):
                rule = store.set_group_rule(subargs[1], **{verb: subargs[2] == "on"})
                return f"群 {rule.group_id} {verb} 已{'开启' if subargs[2] == 'on' else '关闭'}。"
            return xhs_help("group")
        verb = subargs[0] if subargs else "status"
        if verb == "status":
            cfg = store.settings()
            return (f"小红书聊天：{'开启' if cfg.enabled else '关闭'} · 模式 {cfg.mode} · 当前等级 {cfg.grade}。\n"
                    "网页端已验证私信与群列表读取接口（/api/im/web/v3/chats、/api/im/web/chats/group、/api/im/web/messages/history）；"
                    "主动私信外发仍需完成逐会话跳转与回读实测。")
        if verb in ("on", "off"):
            cfg = store.update_settings(enabled=verb == "on")
            return f"小红书聊天已{'开启' if cfg.enabled else '关闭'}（等级 {cfg.grade}）。"
        if verb == "mode" and len(subargs) == 2 and subargs[1] in ("auto", "poll"):
            cfg = store.update_settings(mode=subargs[1])
            return f"小红书聊天同步模式已设为 {cfg.mode}。"
        if verb == "access" and len(subargs) in (2, 3):
            if len(subargs) == 2:
                return f"账号 {subargs[1][-6:]} 私聊准入：{store.get_access(subargs[1])}"
            state = store.set_access(subargs[1], subargs[2])
            return f"账号 {subargs[1][-6:]} 私聊准入已设为 {state}。"
        if verb == "sync":
            provider = XhsChatProvider(self.browser, authorize, self.root, account)
            summary = await provider.sync_conversations()
            unread_dm = len((summary.get("unread") or {}).get("user_chat_unread_counts") or {})
            unread_grp = len((summary.get("unread") or {}).get("group_chat_unread_counts") or {})
            return f"已同步小红书会话：私聊 {len(summary['private'])}（未读 {unread_dm}），群聊 {len(summary['group'])}（未读 {unread_grp}）。"
        return xhs_help("chat")


def _is_readonly_management_xhs(words):
    if len(words) < 2:
        return True
    action = words[1]
    if action in ("status", "capabilities", "help", "verify", "search", "feed", "author", "read", "deep", "image", "comments", "recommend"):
        return True
    if action in ("explore", "interact", "policy") and len(words) == 3 and words[2] == "status":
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
