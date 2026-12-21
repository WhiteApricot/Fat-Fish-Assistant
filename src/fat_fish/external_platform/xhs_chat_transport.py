"""Chromium-backed Xiaohongshu chat transport (DM & read-only group sync)."""
from urllib.parse import urlsplit

from fat_fish.communication.model import Capability, NotSubmitted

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


def parse_chat_summary(payload):
    data = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else payload
    if not isinstance(data, dict):
        return []
    chats = data.get("chats")
    if not isinstance(chats, list):
        return []
    out = []
    for row in chats:
        if not isinstance(row, dict):
            continue
        peer = row.get("chat_user_id") or row.get("group_id") or row.get("id")
        if not peer:
            continue
        out.append({
            "conv_id": str(peer),
            "max_store_id": int(row.get("max_store_id") or 0),
            "last_msg_time": int(row.get("last_msg_time") or 0),
            "last_msg_content": str(row.get("last_msg_content") or "")[:200],
        })
    return out


class XhsChatProvider:
    """Registerable CommunicationRuntime endpoint for Xiaohongshu private DM and read-only groups."""

    capabilities = frozenset({Capability.DIRECT_MESSAGE})
    requires_native_access = True

    def __init__(self, runtime, authorize, root, account):
        self.runtime = runtime
        self.authorize = authorize
        self.root = root
        self.account = native_id(account)
        self.store = XhsChatStore(root / self.account / "xhs-chat.sqlite3", self.account)
        self._started = False

    async def start(self):
        self._started = True

    async def stop(self):
        self._started = False

    async def healthy(self):
        return self._started

    async def sync_conversations(self):
        """Poll unread, private chat list, and group chat list over official /chat."""
        async def load(page):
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
            await page.goto(CHAT_URL, wait_until="domcontentloaded", timeout=20000)
            await page.wait_for_timeout(3500)
            for kind, payload in captured:
                items = parse_chat_summary(payload)
                if items:
                    results[kind] = items
            return results

        return await self.runtime.run(self.authorize, expected=self.account, approved_action=load)

    async def sync_first_messages(self):
        """Open the first visible conversation item and return parsed history messages."""
        async def load_history(page):
            async with page.expect_response(history_response, timeout=15000) as resp:
                await page.goto(CHAT_URL, wait_until="domcontentloaded", timeout=20000)
                await page.locator(".xhs-im-conv-item").first.wait_for(timeout=15000)
                await page.locator(".xhs-im-conv-item").first.click(timeout=5000)
            payload = await (await resp.value).json()
            data = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else payload
            return (data.get("out_message_list") if isinstance(data, dict) else None) or []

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

    async def send_checked(self, target, message, allowed):
        if not await allowed():
            raise NotSubmitted("Authorization revoked before Xiaohongshu DM send")
        text = str(message.text or "").strip()
        if not text:
            raise NotSubmitted("Empty message")
        # Verified outbound requires an explicitly linked owner conversation.
        if not self.store.settings().enabled:
            raise NotSubmitted("Xiaohongshu chat is disabled")
        raise NotSubmitted("Outbound DM send awaits verified per-target conversation navigation")
