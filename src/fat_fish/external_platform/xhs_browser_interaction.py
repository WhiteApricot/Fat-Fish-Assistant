"""Chromium-backed trusted notification polling, evidence snapshots, and comment replies."""
from urllib.parse import urlencode, urlsplit

from .xhs_auth import Unavailable
from .xhs_browser import BrowserReader, COMMENTS, DETAIL, verified_card
from .xhs_interaction import Page
from .xhs_interaction_evidence import native_id
from .xhs_interaction_transport import InteractionTransport, _evidence
from .xhs_notes import Target


API_HOSTS = frozenset({"edith.xiaohongshu.com", "www.xiaohongshu.com"})


def mentions_response(response):
    url = urlsplit(response.url)
    return (url.scheme == "https" and url.netloc in API_HOSTS
            and url.path == "/api/sns/web/v1/you/mentions" and response.ok)


def comment_post_response(response):
    url = urlsplit(response.url)
    return (url.scheme == "https" and url.netloc in API_HOSTS
            and url.path == "/api/sns/web/v1/comment/post" and response.ok)


def like_note_response(response):
    url = urlsplit(response.url)
    return (url.scheme == "https" and url.netloc in API_HOSTS
            and url.path == "/api/sns/web/v1/note/like" and response.ok)


def collect_note_response(response):
    url = urlsplit(response.url)
    return (url.scheme == "https" and url.netloc in API_HOSTS
            and url.path == "/api/sns/web/v1/note/collect" and response.ok)


def parse_mentions_page(payload):
    data = payload.get("data") if isinstance(payload, dict) and "data" in payload else payload
    if not isinstance(data, dict) or not isinstance(data.get("message_list"), list):
        raise ValueError("missing mentions payload")
    events = []
    for raw in data["message_list"]:
        if not isinstance(raw, dict):
            continue
        note = (raw.get("item_info") or {}).get("id")
        comment = (raw.get("comment_info") or {}).get("id")
        if note and comment:
            events.append((native_id(note), native_id(comment)))
    has_more = bool(data.get("has_more"))
    cursor = data.get("strCursor") or data.get("cursor")
    if has_more and not cursor:
        raise ValueError("missing continuation")
    return Page(tuple(events), str(cursor) if has_more else None)


def parse_mentions_targets(payload):
    data = payload.get("data") if isinstance(payload, dict) and "data" in payload else payload
    if not isinstance(data, dict) or not isinstance(data.get("message_list"), list):
        return ()
    targets = []
    for raw in data["message_list"]:
        if not isinstance(raw, dict):
            continue
        item = raw.get("item_info") or {}
        note = item.get("id")
        token = item.get("xsec_token") or item.get("xsecToken") or ""
        if note and token:
            try:
                targets.append(Target(native_id(note), str(token), "pc_notice"))
            except ValueError:
                pass
    return tuple(targets)


class BrowserInteractionClient(BrowserReader, InteractionTransport):
    """Reuse InteractionLedger and trusted-relation checks over official Chromium pages."""

    async def _snapshot(self, task, *, comments=True, pages=1):
        if comments:
            _, loaded = await self.comments(task, public_evidence=True, pages=pages)
            card = loaded["note_card"]
            # If anonymous cloud observer hit /404 on BOT's own note, an active comment from
            # another user is native proof the note is publicly accessible (private notes cannot
            # receive comments from other accounts).
            if (not card.get("public_verified")
                    and str((card.get("user") or {}).get("user_id") or "") == self.account):
                for raw in loaded.get("comments") or ():
                    uid = str(((raw.get("user_info") or {}).get("user_id")) or "")
                    if uid and uid != self.account and raw.get("invalid") is not True and raw.get("status") == 0:
                        card["public_verified"] = True
                        break
            return _evidence(self.account, card, loaded["comments"])
        card = await self.read(task)
        return _evidence(self.account, card, ())

    async def notification_evidence(self, task, comment):
        evidence, _ = await self._snapshot(task)
        if comment not in evidence.detail.comments:
            evidence, _ = await self._snapshot(task, pages=3)
        return evidence

    async def poll_interactions(self, *, include_existing=False):
        async def load_notifications(page):
            async with page.expect_response(mentions_response, timeout=15000) as resp:
                await page.goto("https://www.xiaohongshu.com/notification",
                                wait_until="domcontentloaded", timeout=15000)
            return await (await resp.value).json()

        payload = await self.runtime.run(self.authorize, expected=self.account, approved_action=load_notifications)
        first_page = parse_mentions_page(payload)
        for target in parse_mentions_targets(payload):
            self.remember(target)

        if include_existing:
            ledger = self.interaction_ledger()
            if first_page.events:
                with ledger.transaction() as db:
                    for note, cid in first_page.events:
                        db.execute("INSERT OR IGNORE INTO xhs_event VALUES(?,?,?,1)", (self.account, note, cid))
                    db.execute("INSERT OR REPLACE INTO xhs_stream VALUES(?,?,?)",
                               (self.account, "mentions", first_page.events[0][1]))
            return list(first_page.events)

        async def fetch(cursor):
            if cursor:
                return Page((), None)
            return first_page

        ledger = self.interaction_ledger()
        try:
            return await ledger.poll_async("mentions", fetch)
        except ValueError as exc:
            if "missing notification boundary" not in str(exc):
                raise
            # Old head rolled off page 1 or was deleted; recover by advancing head and queueing unseen events.
            recovered = []
            with ledger.transaction() as db:
                seen = {
                    (r["note"], r["cid"])
                    for r in db.execute("SELECT note, cid FROM xhs_event WHERE bot=?", (self.account,)).fetchall()
                }
                for note, cid in first_page.events:
                    if (note, cid) not in seen:
                        db.execute("INSERT OR IGNORE INTO xhs_event VALUES(?,?,?,1)", (self.account, note, cid))
                        recovered.append((note, cid))
                if first_page.events:
                    db.execute("INSERT OR REPLACE INTO xhs_stream VALUES(?,?,?)",
                               (self.account, "mentions", first_page.events[0][1]))
            return recovered

    async def submit_interaction(self, intent):
        note = native_id(intent.note)
        action = intent.action
        if action not in ("comment", "reply", "like", "favorite"):
            raise Unavailable("当前仅支持受控评论、父评回复、点赞与收藏，暂不支持该互动动作。")
        target = await self.target(note)

        if action in ("like", "favorite"):
            async def toggle_checked(page):
                query = urlencode({"xsec_token": target.token, "xsec_source": target.source}) if target.token else ""
                await page.goto(target.canonical + ("?" + query if query else ""),
                                wait_until="domcontentloaded", timeout=20000)
                await page.wait_for_function(DETAIL, arg=target.note, timeout=10000)
                detail = await page.evaluate(DETAIL, target.note)
                verified_card({"items": [{"id": target.note, "note_card": detail}]}, target)
                info = detail.get("interact_info") or {}
                if action == "like" and info.get("liked") is True:
                    return False
                if action == "favorite" and info.get("collected") is True:
                    return False
                selector = (
                    ".engage-bar-style .like-wrapper, .interact-container .like-wrapper"
                    if action == "like"
                    else ".engage-bar-style .collect-wrapper, .interact-container .collect-wrapper"
                )
                matcher = like_note_response if action == "like" else collect_note_response
                control = page.locator(selector).filter(visible=True)
                await control.first.wait_for(timeout=5000)
                if await control.count() == 0:
                    raise Unavailable("未找到唯一可核实的点赞或收藏控件，未提交。")
                if not await self.authorize():
                    raise PermissionError
                async with page.expect_response(matcher, timeout=15000):
                    await control.first.click(timeout=5000)
                return True

            await self.runtime.run(self.authorize, expected=self.account, approved_action=toggle_checked)
            return dict(evidence=(await self._snapshot(note, comments=False))[0])

        async def post_comment(page):
            query = urlencode({"xsec_token": target.token, "xsec_source": target.source}) if target.token else ""
            await page.goto(target.canonical + ("?" + query if query else ""),
                            wait_until="domcontentloaded", timeout=20000)
            await page.wait_for_function(DETAIL, arg=target.note, timeout=10000)
            detail = await page.evaluate(DETAIL, target.note)
            verified_card({"items": [{"id": target.note, "note_card": detail}]}, target)
            if action == "reply":
                await page.wait_for_function(COMMENTS, arg=target.note, timeout=10000)
                loaded = await page.evaluate(COMMENTS, target.note)
                if not loaded:
                    raise Unavailable("未加载目标父评，已停止回复。")
                evidence, _ = _evidence(self.account, {"note_id": target.note, "user": detail["user"]},
                                        loaded["comments"])
                parent_id = native_id(intent.parent)
                if parent_id not in evidence.detail.comments:
                    raise Unavailable("已加载评论中未核实目标父评，已停止回复。")
                reply_btn = page.locator(f"#comment-{parent_id} .reply, [data-id='{parent_id}'] .reply").filter(visible=True)
                if await reply_btn.count() != 1:
                    raise Unavailable("未找到唯一可核实的父评回复入口，未提交。")
                await reply_btn.click(timeout=5000)
            editor = page.locator("#content-textarea, [contenteditable='true'].content-input").filter(visible=True)
            await editor.first.wait_for(timeout=5000)
            if await editor.count() != 1:
                raise Unavailable("未找到唯一可核实的评论输入框，未提交。")
            await editor.click(force=True, timeout=5000)
            await page.keyboard.insert_text(intent.body)
            send_btn = page.get_by_role("button", name="发送", exact=True).filter(visible=True)
            await send_btn.first.wait_for(timeout=5000)
            await send_btn.click(trial=True, timeout=5000)
            if not await self.authorize():
                raise PermissionError
            async with page.expect_response(comment_post_response, timeout=15000) as resp:
                await send_btn.click(timeout=5000)
            return await (await resp.value).json()

        result = await self.runtime.run(self.authorize, expected=self.account, approved_action=post_comment)
        data = result.get("data") if isinstance(result, dict) and isinstance(result.get("data"), dict) else result
        comment_id = ((data.get("comment") or {}).get("id") or data.get("comment_id")) if isinstance(data, dict) else None
        return await self.interaction_receipt(intent.operation, note, expected=comment_id)
