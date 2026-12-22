"""Chromium-backed Xiaohongshu chat transport (DM send/receive & read-only group sync)."""
import asyncio
import json
import re
import time
from urllib.parse import parse_qs, urlencode, urlsplit

from fat_fish.communication.model import Capability, ChatKind, NotSubmitted, ProviderId

from .xhs_auth import Unavailable
from .xhs_chat import XhsChatStore
from .xhs_interaction_evidence import native_id
from .xhs_notes import shared_note

CHAT_URL = "https://www.xiaohongshu.com/chat"
IM_HOST = "edith.xiaohongshu.com"
_NOTE_HEX = re.compile(r"^[0-9a-f]{24}$")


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
    return (
        _match_path(response, "/api/im/web/messages/history")
        or _match_path(response, "/api/im/web/red/group/messages/history")
    )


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


def _is_xhscdn_url(value):
    if not isinstance(value, str) or not value.startswith(("https://", "http://")) or "\\" in value:
        return False
    parsed = urlsplit(value)
    host = parsed.netloc.lower()
    return (host.endswith(".xhscdn.com") and host != ".xhscdn.com"
            and all(ch.isalnum() or ch in "-." for ch in host))


def _scan_nested_payload(obj, state, depth=0):
    if depth > 4:
        return
    if isinstance(obj, str):
        s = obj.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                _scan_nested_payload(json.loads(s), state, depth + 1)
            except ValueError:
                pass
        return
    if isinstance(obj, list):
        for item in obj[:12]:
            _scan_nested_payload(item, state, depth + 1)
        return
    if not isinstance(obj, dict):
        return

    nid = obj.get("note_id") or obj.get("noteId")
    if not (isinstance(nid, str) and _NOTE_HEX.fullmatch(nid.strip())):
        if obj.get("type") == "note" and isinstance(obj.get("id"), str) and _NOTE_HEX.fullmatch(obj["id"].strip()):
            nid = obj["id"].strip()
    if isinstance(nid, str) and _NOTE_HEX.fullmatch(nid.strip()) and not state["note_link"]:
        tok = obj.get("xsec_token") or obj.get("xsecToken")
        link_val = obj.get("link")
        if not tok and isinstance(link_val, str) and link_val.startswith("xhsdiscover://"):
            qs = parse_qs(urlsplit(link_val).query)
            tok = (qs.get("xsec_token") or [None])[0]
        base = f"https://www.xiaohongshu.com/explore/{nid.strip()}"
        if isinstance(tok, str) and tok.strip():
            base = f"{base}?{urlencode({'xsec_token': tok.strip()})}"
        state["note_link"] = base
    link_val = obj.get("link")
    if isinstance(link_val, str):
        if link_val.startswith("xhsdiscover://item/") and not state["note_link"]:
            parsed_link = urlsplit(link_val)
            cand = parsed_link.path.strip("/").split("/")[-1]
            if _NOTE_HEX.fullmatch(cand):
                tok = (parse_qs(parsed_link.query).get("xsec_token") or [None])[0]
                base = f"https://www.xiaohongshu.com/explore/{cand}"
                if tok:
                    base = f"{base}?{urlencode({'xsec_token': tok})}"
                state["note_link"] = base
        elif _is_xhscdn_url(link_val) and state["content_type"] == 2:
            https_val = "https://" + link_val.split("://", 1)[1]
            if https_val not in state["image_urls"]:
                state["image_urls"].append(https_val)
    title = obj.get("title") or obj.get("note_title") or obj.get("display_title")
    if isinstance(title, str) and title.strip() and not state["title"]:
        state["title"] = title.strip()[:120]

    for key in ("share_url", "shareUrl", "jump_url", "jumpUrl", "note_url", "url"):
        val = obj.get(key)
        if isinstance(val, str):
            if not state["note_link"]:
                found = shared_note(val)
                if found:
                    state["note_link"] = found
            if key in ("url", "image_url", "origin_url", "url_default") and _is_xhscdn_url(val):
                https_val = "https://" + val.split("://", 1)[1]
                if https_val not in state["image_urls"]:
                    state["image_urls"].append(https_val)

    for key in ("image_url", "origin_url", "url_default", "urlDefault", "pic_url"):
        val = obj.get(key)
        if _is_xhscdn_url(val):
            https_val = "https://" + val.split("://", 1)[1]
            if https_val not in state["image_urls"]:
                state["image_urls"].append(https_val)

    for key in ("audio_url", "voice_url", "audioUrl", "voiceUrl"):
        val = obj.get(key)
        if isinstance(val, str) and val.startswith(("https://", "http://")):
            state["has_voice"] = True
            if _is_xhscdn_url(val) and not state["voice_url"]:
                state["voice_url"] = "https://" + val.split("://", 1)[1]
        elif val:
            state["has_voice"] = True
    if "voiceFileId" in obj or state["content_type"] == 9:
        state["has_voice"] = True
        lval = obj.get("link")
        if _is_xhscdn_url(lval) and not state["voice_url"]:
            state["voice_url"] = "https://" + lval.split("://", 1)[1]
    if str(obj.get("type") or "").lower() in ("audio", "voice"):
        state["has_voice"] = True
    if "duration" in obj and ("audio" in obj or "voice" in obj or "voiceFileId" in obj):
        state["has_voice"] = True

    if isinstance(obj.get("content"), str) and not obj["content"].strip().startswith("{"):
        txt = obj["content"].strip()
        if txt and not state["inner_text"]:
            state["inner_text"] = txt[:2000]
            if not state["note_link"]:
                found = shared_note(txt)
                if found:
                    state["note_link"] = found

    for val in obj.values():
        if isinstance(val, (dict, list)) or (isinstance(val, str) and val.strip().startswith("{")):
            _scan_nested_payload(val, state, depth + 1)


def extract_message_payload(msg, *, history_by_id=None, bot_id=None):
    """Parse XHS IM message wrapper into text, note_link, image_urls, voice_url, mentions, and ref chain."""
    if not isinstance(msg, dict):
        return {"text": "", "note_link": None, "note_title": "", "image_urls": (), "voice_url": None, "mentions": (), "content_type": None}
    raw = msg.get("content")
    if raw is None:
        return {"text": "", "note_link": None, "note_title": "", "image_urls": (), "voice_url": None, "mentions": (), "content_type": None}

    outer = None
    if isinstance(raw, dict):
        outer = raw
    else:
        raw_str = str(raw).strip()
        if not raw_str:
            return {"text": "", "note_link": None, "note_title": "", "image_urls": (), "voice_url": None, "mentions": (), "content_type": None}
        if raw_str.startswith("{"):
            try:
                parsed = json.loads(raw_str)
                if isinstance(parsed, dict):
                    outer = parsed
            except ValueError:
                pass
        if outer is None:
            return {
                "text": raw_str[:2000],
                "note_link": shared_note(raw_str),
                "note_title": "",
                "image_urls": (),
                "voice_url": None,
                "mentions": (),
                "content_type": None,
            }

    ctype = outer.get("content_type")
    state = {
        "content_type": ctype,
        "inner_text": "",
        "title": "",
        "note_link": None,
        "image_urls": [],
        "voice_url": None,
        "has_voice": ctype == 9,
    }
    _scan_nested_payload(outer, state)

    text = state["inner_text"]
    if state["note_link"]:
        if state["title"] and state["title"] not in text:
            text = f"[分享] {state['title']}\n{state['note_link']}"
        elif not text:
            text = state["note_link"]
        elif state["note_link"] not in text:
            text = f"{text}\n{state['note_link']}"
    elif state["image_urls"] and not text:
        text = "[图片消息]"
    elif (ctype == 2 or ("图片" in text and not state["image_urls"] and len(text) <= 12)) and not state["image_urls"]:
        text = "[图片消息（小红书网页端未提供可读原图）]"
    elif state["has_voice"]:
        text = "[语音消息]" if state["voice_url"] else "[语音消息（小红书网页端暂未提供可读音频）]"
    elif not text:
        for key in ("text", "msg"):
            val = outer.get(key)
            if isinstance(val, str) and val.strip():
                text = val.strip()[:2000]
                break

    reply_to = quoted_sender = quote_text = None
    ref = msg.get("ref_message")
    if isinstance(ref, dict):
        reply_to = str(ref.get("id") or ref.get("uuid") or ref.get("store_id") or "") or None
        quoted_sender = str(ref.get("sender_id") or "") or None
        chain_texts = []
        seen_ids = set()
        cur = ref
        depth = 0
        while isinstance(cur, dict) and depth < 3:
            cid = str(cur.get("id") or cur.get("uuid") or "")
            if cid and cid in seen_ids:
                break
            if cid:
                seen_ids.add(cid)
            parsed_ref = extract_message_payload(cur)
            if parsed_ref["text"]:
                label = "直接引用" if depth == 0 else f"第{depth + 1}层更早引用"
                chain_texts.append(f"{label}：{parsed_ref['text'][:300]}")
            nxt = cur.get("ref_message")
            if not isinstance(nxt, dict) and history_by_id and cid:
                cached = history_by_id.get(cid)
                if isinstance(cached, dict):
                    nxt = cached.get("ref_message")
            cur = nxt
            depth += 1
        if chain_texts:
            nearby = []
            if history_by_id:
                ref_sid = ref.get("store_id")
                if ref_sid is None:
                    cached_ref = history_by_id.get(str(ref.get("id") or ref.get("uuid") or ""))
                    ref_sid = cached_ref.get("store_id") if isinstance(cached_ref, dict) else None
                try:
                    ref_sid_int = int(ref_sid) if ref_sid is not None else None
                except (TypeError, ValueError):
                    ref_sid_int = None
                if ref_sid_int is not None:
                    ordered = sorted(
                        (r for r in history_by_id.values() if isinstance(r, dict) and r.get("store_id") is not None),
                        key=lambda r: int(r.get("store_id") or 0),
                    )
                    ctx_rows = [
                        r for r in ordered
                        if ref_sid_int - 2 <= int(r.get("store_id") or 0) <= ref_sid_int + 2
                        and int(r.get("store_id") or 0) != ref_sid_int
                    ]
                    bot_uid = msg.get("receiver_id") if msg.get("sender_id") != msg.get("receiver_id") else None
                    for r in ctx_rows[-4:]:
                        parsed_ctx = extract_message_payload(r)
                        if parsed_ctx["text"]:
                            who = "我" if (bot_uid and r.get("sender_id") == bot_uid) else "对方"
                            nearby.append(f"{who}：{parsed_ctx['text'][:160]}")
            if nearby:
                chain_texts.append("引用消息附近上下文：\n" + "\n".join(nearby))
            quote_text = "\n".join(chain_texts)

    mentions = []
    at_names = []
    cmd_raw = msg.get("command")
    if isinstance(cmd_raw, str) and cmd_raw.strip().startswith("{"):
        try:
            cmd_obj = json.loads(cmd_raw)
            if isinstance(cmd_obj, dict) and cmd_obj.get("type") == "AtMe":
                info_raw = cmd_obj.get("info")
                info_obj = json.loads(info_raw) if isinstance(info_raw, str) and info_raw.strip().startswith("{") else info_raw
                if isinstance(info_obj, dict):
                    for entry in info_obj.get("atUsers") or []:
                        if isinstance(entry, dict):
                            uid = str(entry.get("userId") or entry.get("user_id") or "").strip()
                            if uid:
                                mentions.append(uid)
                            uname = str(entry.get("userName") or entry.get("user_name") or "").strip()
                            if uname:
                                at_names.append(uname)
        except ValueError:
            pass
    for src in (outer, msg):
        if not isinstance(src, dict):
            continue
        for key in ("at_user_ids", "atUserIds", "at_users", "mentions"):
            val = src.get(key)
            if isinstance(val, list):
                for entry in val:
                    if isinstance(entry, str) and entry.strip():
                        mentions.append(entry.strip())
                    elif isinstance(entry, dict):
                        uid = entry.get("user_id") or entry.get("userId") or entry.get("id")
                        if isinstance(uid, str) and uid.strip():
                            mentions.append(uid.strip())
    if bot_id and text and any(tag in text for tag in ("@我只是个传说", "@小肥鱼", "@肥鱼", "@大肥鱼")):
        if str(bot_id) not in mentions:
            mentions.append(str(bot_id))
    # Strip leading @<bot_name> so "@小肥鱼 /whitelist add" reaches the shared command parser cleanly.
    if bot_id and str(bot_id) in mentions and text:
        for name in (*at_names, "小肥鱼", "我只是个传说", "肥鱼", "大肥鱼"):
            prefix = f"@{name}"
            if text.startswith(prefix):
                text = text[len(prefix):].lstrip()
                break

    return {
        "text": text[:2000],
        "note_link": state["note_link"],
        "note_title": state["title"],
        "image_urls": tuple(state["image_urls"][:4]),
        "voice_url": state["voice_url"],
        "mentions": tuple(dict.fromkeys(mentions)),
        "content_type": ctype,
        "reply_to": reply_to,
        "quoted_sender": quoted_sender,
        "quote_text": quote_text,
    }


def extract_message_text(msg):
    return extract_message_payload(msg)["text"]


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

    capabilities = frozenset({Capability.DIRECT_MESSAGE, Capability.GROUP_MESSAGE})
    verification_capabilities = frozenset({Capability.DIRECT_MESSAGE, Capability.GROUP_MESSAGE})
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
        self._msg_history_by_id = {}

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
        if event.conversation.kind is ChatKind.GROUP:
            return event.sender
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
                for row in batch:
                    if isinstance(row, dict):
                        rid = str(row.get("id") or row.get("uuid") or "")
                        if rid:
                            self._msg_history_by_id[rid] = row
                if len(self._msg_history_by_id) > 500:
                    for old_key in list(self._msg_history_by_id.keys())[:-500]:
                        self._msg_history_by_id.pop(old_key, None)
                new_msgs = self.store.apply_messages(kind, cid, batch)
                for msg in new_msgs:
                    if kind == "group" and str(msg.get("sender_id") or "") == cid:
                        continue
                    parsed = extract_message_payload(msg, history_by_id=self._msg_history_by_id, bot_id=self.account)
                    if not (parsed["text"] or parsed["note_link"] or parsed["image_urls"] or parsed["voice_url"]):
                        continue
                    fresh.append({
                        "kind": kind,
                        "conv_id": cid,
                        "sender_id": str(msg.get("sender_id") or ""),
                        "msg_id": str(msg.get("id") or ""),
                        "store_id": int(msg.get("store_id") or 0),
                        "text": parsed["text"],
                        "note_link": parsed["note_link"],
                        "note_title": parsed.get("note_title") or "",
                        "image_urls": parsed["image_urls"],
                        "voice_url": parsed.get("voice_url"),
                        "mentions": parsed.get("mentions") or (),
                        "reply_to": parsed.get("reply_to"),
                        "quoted_sender": parsed.get("quoted_sender"),
                        "quote_text": parsed.get("quote_text"),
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
            lines = clean_text.split("\n")
            for idx, line in enumerate(lines):
                if idx > 0:
                    await page.keyboard.press("Shift+Enter")
                if line:
                    await page.keyboard.insert_text(line)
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
