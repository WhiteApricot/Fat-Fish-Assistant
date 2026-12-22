"""Chromium-backed Xiaohongshu chat transport (DM send/receive & read-only group sync)."""
import asyncio
import json
import time
from urllib.parse import urlsplit

from fat_fish.communication.model import Capability, ChatKind, NotSubmitted, ProviderId

from .xhs_auth import Unavailable
from .xhs_chat import XhsChatStore
from .xhs_interaction_evidence import native_id

CHAT_URL = "https://www.xiaohongshu.com/chat"
IM_HOST = "edith.xiaohongshu.com"


def _match_path(response, path):
    u = urlsplit(response.url)
    return u.scheme == "https" and u.netloc == IM_HOST and u.path == path and response.ok


def chats_v3_response(response):
    return _match_path(response, "/api/im/web/v3/chats")


def group_chats_response(response):
    return _match_path(response, "/api/im/web/chats/group")


def unread_response(response):
    return _match_path(response, "/api/im/web/chat/get_unread")


def history_response(response):
    return _match_path(response, "/api/im/web/messages/history")


def _row_is_following(row):
    info = row.get("info") if isinstance(row.get("info"), dict) else {}
    if info.get("is_block") is True:
        return False
    status = str(info.get("follow_status") or "").strip().upper()
    return status in {"BOTH", "FOLLOWING", "FOLLOW"} or info.get("is_friend") is True


def parse_chat_summary(payload):
    data = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else payload
    if not isinstance(data, dict):
        return []
    chats = data.get("chats")
    if not isinstance(chats, list):
        return []
    out = []
    seen = set()
    for row in chats:
        if not isinstance(row, dict):
            continue
        peer = row.get("chat_user_id") or row.get("group_id") or row.get("id")
        if not peer:
            continue
        cid = str(peer)
        if cid in seen:
            continue
        seen.add(cid)
        out.append({
            "conv_id": cid,
            "max_store_id": int(row.get("max_store_id") or 0),
            "last_msg_time": int(row.get("last_msg_time") or 0),
            "last_msg_content": str(row.get("last_msg_content") or "")[:200],
            "is_following": _row_is_following(row),
        })
    return out


def extract_message_text(msg):
    if not isinstance(msg, dict):
        return ""
    raw = msg.get("content")
    if raw is None:
        return ""
    if isinstance(raw, dict):
        for key in ("text", "content", "msg"):
            val = raw.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()[:2000]
        return ""
    text = str(raw).strip()
    if text.startswith("{"):
        try:
            obj = json.loads(text)
        except ValueError:
            return text[:2000]
        if isinstance(obj, dict):
            for key in ("text", "content", "msg"):
                val = obj.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()[:2000]
            if isinstance(obj.get("title"), str) and obj["title"].strip():
                return obj["title"].strip()[:2000]
            return ""
    return text[:2000]


def _extract_history_list(payload):
    data = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else payload
    rows = data.get("out_message_list") if isinstance(data, dict) else None
    return rows if isinstance(rows, list) else []


def _conv_item_selector(conv_id):
    safe = "".join(ch for ch in str(conv_id or "") if ch.isalnum() or ch in ("_", "-"))
    if not safe:
        raise ValueError("Invalid conversation ID")
    return f'.xhs-im-conv-item[data-conv-id="{safe}"]'


def _unread_count_map(unread_payload, key):
    raw = (unread_payload or {}).get(key)
    if not isinstance(raw, dict):
        return {}
    out = {}
    for cid, count in raw.items():
        try:
            if int(count) > 0:
                out[str(cid)] = int(count)
        except (TypeError, ValueError):
            continue
    return out


class XhsChatProvider:
    """Registerable CommunicationRuntime endpoint for Xiaohongshu private DM and read-only groups."""

    capabilities = frozenset({Capability.DIRECT_MESSAGE})
    verification_capabilities = frozenset({Capability.DIRECT_MESSAGE})
    requires_native_access = False

    def __init__(self, runtime, authorize, root, account):
        self.runtime = runtime
        self.authorize = authorize
        self.root = root
        self.account = native_id(account)
        self.bot = self.account
        self.address = ProviderId("xhs", "xhs")
        self.store = XhsChatStore(root / self.account / "xhs-chat.sqlite3", self.account)
        self._started = False
        self._following_cache = {}

    def is_following(self, user_id):
        entry = self._following_cache.get(str(user_id))
        if not entry:
            return False
        stamp, val = entry
        if time.monotonic() - stamp > 120:
            self._following_cache.pop(str(user_id), None)
            return False
        return bool(val)

    async def start(self):
        self._started = True

    async def stop(self):
        self._started = False

    async def healthy(self):
        return self._started

    async def verify_account(self, event):
        if event.conversation.provider != self.address:
            return None
        subject = event.sender.subject
        if self.store.get_access(subject) == "deny":
            return None
        if (self.is_following(subject)
                or self.store.is_dm_allowed(subject)
                or str(getattr(event, "text", "") or "").strip().startswith("/link ")):
            return event.sender
        return None

    async def refresh_native_access(self, event, message, identities):
        room, account = message.conversation, message.sender
        if room.kind is not ChatKind.PRIVATE or room.provider != self.address or room.bot != self.bot:
            return None
        if self.store.get_access(account.subject) == "deny":
            identities.set_native_access(account, room, allowed=False)
            return False
        if self.is_following(account.subject) or self.store.is_dm_allowed(account.subject):
            identities.set_native_access(account, room, allowed=True)
            await asyncio.to_thread(identities.admit_native_member, account, room)
            return True
        return None

    async def _load_chat_summaries(self, page):
        results = {"unread": {}, "private": [], "group": []}
        captured = []

        async def on_resp(resp):
            try:
                if unread_response(resp):
                    results["unread"] = (await resp.json()).get("data") or {}
                elif chats_v3_response(resp):
                    captured.append(("private", await resp.json()))
                elif group_chats_response(resp):
                    captured.append(("group", await resp.json()))
            except Exception:
                pass

        page.on("response", on_resp)
        try:
            try:
                async with page.expect_response(chats_v3_response, timeout=5000) as resp_info:
                    await page.goto(CHAT_URL, wait_until="domcontentloaded", timeout=20000)
                captured.append(("private", await (await resp_info.value).json()))
            except Exception:
                pass
            await page.wait_for_timeout(300)
        finally:
            try:
                page.remove_listener("response", on_resp)
            except Exception:
                pass
        for kind, payload in captured:
            items = parse_chat_summary(payload)
            if items:
                results[kind] = items
                if kind == "private":
                    now = time.monotonic()
                    for item in items:
                        self._following_cache[item["conv_id"]] = (now, bool(item.get("is_following")))
        return results

    async def _open_and_read_history(self, page, conv_id):
        locator = page.locator(_conv_item_selector(conv_id)).first
        await locator.wait_for(timeout=15000)
        async with page.expect_response(history_response, timeout=15000) as resp:
            await locator.click(timeout=5000)
        payload = await (await resp.value).json()
        return _extract_history_list(payload)

    def _stored_cursor(self, kind, conv_id):
        with self.store._tx() as db:
            row = db.execute(
                "SELECT max_store_id, initialized FROM xhs_chat_cursor WHERE bot=? AND kind=? AND conv_id=?",
                (self.account, kind, str(conv_id)),
            ).fetchone()
        if not row:
            return None, 0
        return bool(row["initialized"]), int(row["max_store_id"])

    async def sync_conversations(self):
        """Poll unread, private chat list, and group chat list over official /chat."""
        return await self.runtime.run(
            self.authorize, expected=self.account, approved_action=self._load_chat_summaries, reuse_page=True
        )

    async def sync_unread_messages(self, *, conv_ids=None):
        """Open conversations with unread/new store_ids, update cursors, return fresh inbound DMs."""
        requested = set(str(c) for c in conv_ids) if conv_ids is not None else None

        async def load(page):
            summary = await self._load_chat_summaries(page)
            unread_dm = _unread_count_map(summary.get("unread"), "user_chat_unread_counts")
            unread_grp = _unread_count_map(summary.get("unread"), "group_chat_unread_counts")
            targets = []
            for kind, rows, unread_map in (
                ("private", summary.get("private") or [], unread_dm),
                ("group", summary.get("group") or [], unread_grp),
            ):
                for row in rows:
                    cid = row["conv_id"]
                    if kind == "group" and not self.store.get_group_rule(cid).allowed:
                        continue
                    if requested is not None:
                        if cid not in requested:
                            continue
                    else:
                        initialized, prev_max = self._stored_cursor(kind, cid)
                        has_new = (not initialized) or row["max_store_id"] > prev_max or cid in unread_map
                        if not has_new:
                            continue
                    targets.append((kind, cid))
            fresh = []
            for kind, cid in targets:
                try:
                    batch = await self._open_and_read_history(page, cid)
                except Exception:
                    continue
                new_msgs = self.store.apply_messages(kind, cid, batch)
                for msg in new_msgs:
                    text = extract_message_text(msg)
                    if not text:
                        continue
                    fresh.append({
                        "kind": kind,
                        "conv_id": cid,
                        "sender_id": str(msg.get("sender_id") or ""),
                        "msg_id": str(msg.get("id") or ""),
                        "store_id": int(msg.get("store_id") or 0),
                        "text": text,
                    })
            return {"summary": summary, "fresh": fresh}

        return await self.runtime.run(
            self.authorize, expected=self.account, approved_action=load, reuse_page=True
        )

    async def sync_first_messages(self):
        """Open the first visible conversation item and return parsed history messages."""
        async def load_history(page):
            async with page.expect_response(history_response, timeout=15000) as resp:
                await page.goto(CHAT_URL, wait_until="domcontentloaded", timeout=20000)
                await page.locator(".xhs-im-conv-item").first.wait_for(timeout=15000)
                await page.locator(".xhs-im-conv-item").first.click(timeout=5000)
            payload = await (await resp.value).json()
            return _extract_history_list(payload)

        messages = await self.runtime.run(self.authorize, expected=self.account, approved_action=load_history)
        fresh = []
        by_conv = {}
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            kind = "group" if msg.get("group_chat") is True else "private"
            conv = str(msg.get("receiver_id") if msg.get("sender_id") == self.account else msg.get("sender_id") or "")
            if not conv:
                continue
            by_conv.setdefault((kind, conv), []).append(msg)
        for (kind, conv), batch in by_conv.items():
            if kind == "group" and not self.store.get_group_rule(conv).allowed:
                continue
            fresh.extend(self.store.apply_messages(kind, conv, batch))
        return fresh

    async def send_text(self, conv_id, text, *, kind="private"):
        """Send a plain text message via official /chat WebSocket editor and verify readback."""
        clean_text = str(text or "").strip()
        if not clean_text:
            raise NotSubmitted("Empty message")
        cid = native_id(conv_id) if kind == "private" else str(conv_id or "").strip()
        if not cid:
            raise NotSubmitted("Invalid target conversation")

        async def do_send(page):
            on_chat = False
            try:
                u = urlsplit(page.url)
                on_chat = u.netloc == "www.xiaohongshu.com" and u.path.startswith("/chat")
            except Exception:
                on_chat = False
            if not on_chat:
                await page.goto(CHAT_URL, wait_until="domcontentloaded", timeout=20000)
            locator = page.locator(_conv_item_selector(cid)).first
            await locator.wait_for(timeout=15000)
            await locator.click(timeout=5000)

            editor = page.locator('.xhs-im-input-bar-editor[contenteditable="true"]').first
            await editor.wait_for(timeout=10000)
            await editor.click(timeout=5000)
            await page.keyboard.insert_text(clean_text)
            await page.wait_for_timeout(150)
            await page.keyboard.press("Enter")
            await page.wait_for_timeout(800)

            cleared = not (await editor.inner_text()).strip()
            if not cleared:
                raise Unavailable("私信发送未确认，请先检查会话记录再重试。")
            return {"conv_id": cid, "store_id": 0, "cleared": cleared, "verified": cleared}

        return await self.runtime.run(
            self.authorize, expected=self.account, approved_action=do_send, reuse_page=True
        )

    async def send_checked(self, target, message, allowed):
        if not await allowed():
            raise NotSubmitted("Authorization revoked before Xiaohongshu DM send")
        text = str(message.text or "").strip()
        if not text:
            raise NotSubmitted("Empty message")
        if not self.store.settings().enabled:
            raise NotSubmitted("Xiaohongshu chat is disabled")
        conv = getattr(target, "conversation_id", None) or getattr(target, "user_id", None) or ""
        try:
            cid = native_id(conv)
        except Exception as exc:
            raise NotSubmitted("Invalid Xiaohongshu target") from exc
        if not self.store.is_dm_allowed(cid):
            raise NotSubmitted("Target is not authorized for Xiaohongshu DM")
        return await self.send_text(cid, text, kind="private")
