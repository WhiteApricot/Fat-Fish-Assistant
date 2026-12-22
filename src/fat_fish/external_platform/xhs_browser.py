"""Optional, local Chromium access through the official note page."""
import asyncio
import logging
import os
import re
from urllib.parse import quote, urlencode, urlsplit

from .xhs_auth import Unavailable
from .xhs_interaction_evidence import native_id
from .xhs_notes import Target, checked_url, public_match, redirect, resolve, verified_card

logger = logging.getLogger(__name__)
HOME = "https://www.xiaohongshu.com/explore"
RESTRICTED = ".fe-verify-box, .verify-box, #captcha"
IDENTITY = """() => {
    const user = window.__INITIAL_STATE__?.user?.userInfo?.value;
    return user && user.guest === false ? user.userId : null;
}"""
DETAIL = """id => {
    const note = window.__INITIAL_STATE__?.note?.noteDetailMap?.[id]?.note;
    if (!note || note.noteId !== id) return null;
    const user = note.user || {};
    const info = note.interactInfo || {};
    return {note_id: note.noteId, title: note.title, desc: note.desc, type: note.type,
            user: {user_id: user.userId, nickname: (user.nickname || user.nickName || '').trim()},
            interact_info: {liked: info.liked === true, collected: info.collected === true},
            image_list: (note.imageList || []).map(i => ({
                url_default: i.urlDefault || i.url, width: i.width, height: i.height
            }))};
}"""
HOMEFEED = """() => {
    const raw = window.__INITIAL_STATE__?.feed?.feeds;
    const list = raw?._rawValue || raw?.value || raw || [];
    if (!Array.isArray(list)) return [];
    return list.filter(x => x && typeof x.id === 'string').map(x => ({
        id: x.id,
        xsec_token: x.xsecToken || x.xsec_token || '',
        title: (x.noteCard?.displayTitle || x.note_card?.display_title || '').trim(),
        author: (x.noteCard?.user?.nickname || x.noteCard?.user?.nickName || x.note_card?.user?.nickname || '').trim(),
    }));
}"""
AUTHOR_STATE_NOTES = """() => {
    const raw = window.__INITIAL_STATE__?.user?.notes;
    const groups = raw?._rawValue || raw?.value || raw || [];
    if (!Array.isArray(groups)) return [];
    const out = [];
    for (const group of groups) {
        if (!Array.isArray(group)) continue;
        for (const x of group) {
            if (x && typeof x.id === 'string') {
                out.push({
                    id: x.id,
                    xsec_token: x.xsecToken || x.xsec_token || '',
                    title: (x.noteCard?.displayTitle || x.note_card?.display_title || '').trim(),
                    author: (x.noteCard?.user?.nickname || x.noteCard?.user?.nickName || x.note_card?.user?.nickname || '').trim(),
                });
            }
        }
    }
    return out;
}"""


def search_notes_response(response):
    url = urlsplit(response.url)
    return (url.scheme == "https"
            and url.netloc in ("so.xiaohongshu.com", "edith.xiaohongshu.com", "www.xiaohongshu.com")
            and url.path in ("/api/sns/web/v2/search/notes", "/api/sns/web/v1/search/notes")
            and response.ok)


def user_posted_response(response):
    url = urlsplit(response.url)
    return (url.scheme == "https"
            and url.netloc in ("edith.xiaohongshu.com", "www.xiaohongshu.com")
            and url.path == "/api/sns/web/v1/user_posted"
            and response.ok)


def _parse_count(raw):
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return max(0, raw)
    text = str(raw).strip().replace(",", "").replace("+", "")
    if not text:
        return None
    try:
        if text.endswith("万"):
            return int(float(text[:-1]) * 10000)
        if text.endswith("千"):
            return int(float(text[:-1]) * 1000)
        return int(float(text))
    except ValueError:
        return None


def _extract_note_rows(items, source, authors=None, likes=None):
    rows = []
    seen = set()
    for item in items or ():
        if not isinstance(item, dict):
            continue
        nid = item.get("id") or item.get("note_id")
        if not isinstance(nid, str):
            continue
        try:
            nid = native_id(nid)
        except ValueError:
            continue
        if nid in seen:
            continue
        seen.add(nid)
        card = item.get("note_card") or item.get("noteCard") or {}
        title = (item.get("title") or card.get("display_title") or card.get("displayTitle") or "").strip() or "无标题"
        user = card.get("user") or item.get("user") or {}
        author = str(item.get("author") or user.get("nickname") or user.get("nickName") or user.get("nick_name") or "").strip()
        if authors is not None and author:
            authors[nid] = author[:60]
        if likes is not None:
            info = card.get("interact_info") or card.get("interactInfo") or item.get("interact_info") or {}
            cnt = _parse_count(info.get("liked_count") if isinstance(info, dict) else None)
            if cnt is None and isinstance(info, dict):
                cnt = _parse_count(info.get("likedCount"))
            if cnt is not None:
                likes[nid] = cnt
        token = str(item.get("xsec_token") or item.get("xsecToken") or "").strip()
        rows.append((Target(nid, token, source if token else ""), title[:120]))
    return rows


COMMENTS = """id => {
    const state = window.__INITIAL_STATE__?.note?.noteDetailMap?.[id];
    if (!state || state.note?.noteId !== id || state.comments?.firstRequestFinish !== true ||
        !Array.isArray(state.comments.list)) return null;
    const project = c => ({id: c.id, note_id: c.noteId, content: c.content,
        invalid: c.invalid, status: c.status, create_time: c.createTime, is_top: c.isTop,
        user_info: {user_id: c.userInfo?.userId, nickname: (c.userInfo?.nickname || c.userInfo?.nickName || '').trim()},
        at_users: (c.atUsers || []).filter(u => /^[a-f0-9]{24}$/.test(u?.userId || ''))
            .map(u => ({user_id: u.userId})),
        target_comment: c.targetComment ? {id: c.targetComment.id,
            user_info: {user_id: c.targetComment.userInfo?.userId}} : null});
    return {comments: state.comments.list.map(c => ({...project(c),
        sub_comments: (c.subComments || []).map(project)})), has_more: false};
}"""


class BrowserRuntime:
    """Serialize official page access and close the entire context after inactivity."""

    def __init__(self, profile, executable, *, idle=30, headless=True):
        self.profile = profile
        self.executable = executable
        self.idle = idle
        self.headless = headless
        self.lock = asyncio.Lock()
        self.driver = self.context = self.page = self.timer = None

    async def _open(self):
        if self.context:
            return
        from playwright.async_api import async_playwright

        self.profile.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.driver = await async_playwright().start()
        try:
            self.context = await self.driver.chromium.launch_persistent_context(
                str(self.profile), executable_path=self.executable, headless=self.headless,
                chromium_sandbox=True, timeout=20000,
            )
            self.page = self.context.pages[0] if self.context.pages else await self.context.new_page()
        except BaseException:
            await self._close()
            raise

    async def _close(self):
        context, driver = self.context, self.driver
        self.context = self.driver = self.page = None
        try:
            if context:
                await context.close()
        finally:
            if driver:
                await driver.stop()

    async def stop(self):
        async with self.lock:
            if self.timer:
                self.timer.cancel()
                self.timer = None
            await self._close()

    def _schedule(self):
        loop = asyncio.get_running_loop()
        self.timer = loop.call_later(self.idle, lambda: asyncio.create_task(self._expire()))

    async def _expire(self):
        async with self.lock:
            if self.timer and self.timer.when() <= asyncio.get_running_loop().time():
                self.timer = None
                try:
                    await self._close()
                except Exception as exc:
                    logger.warning("XHS browser idle close failed (%s)", type(exc).__name__)

    async def _visit(self, url):
        await self.page.goto(url, wait_until="domcontentloaded", timeout=20000)
        if checked_url(self.page.url).netloc != "www.xiaohongshu.com":
            raise Unavailable("未到达小红书官方页面。")
        if (await self.page.locator(RESTRICTED).count()
                or await self.page.get_by_text("安全限制", exact=True).count()):
            raise Unavailable("小红书页面要求验证，已停止。")

    async def run(self, authorize, *, expected, target=None, comments=False, comment_pages=1,
                  public_evidence=False, approved_action=None, reuse_page=False):
        async with self.lock:
            if not await authorize():
                raise PermissionError
            if self.timer:
                self.timer.cancel()
                self.timer = None
            try:
                await self._open()
                actual = None
                if reuse_page and self.page is not None:
                    try:
                        if checked_url(self.page.url).netloc == "www.xiaohongshu.com":
                            current_uid = await self.page.evaluate(IDENTITY)
                            if current_uid and expected and native_id(current_uid) == native_id(expected):
                                actual = native_id(current_uid)
                    except Exception:
                        actual = None
                if actual is None:
                    await self._visit(HOME)
                    try:
                        await self.page.wait_for_function(IDENTITY, timeout=8000)
                        actual = native_id(await self.page.evaluate(IDENTITY))
                    except Exception:
                        raise Unavailable("浏览器会话未通过账号核验。") from None
                    if expected and actual != native_id(expected):
                        raise Unavailable("官方页面显示的账号与预期 BOT 不符。")
                if not await authorize():
                    raise PermissionError
                if approved_action is not None:
                    return await approved_action(self.page)
                if target is None:
                    return actual
                query = urlencode({"xsec_token": target.token, "xsec_source": target.source}) if target.token else ""
                await self._visit(target.canonical + ("?" + query if query else ""))
                await self.page.wait_for_function(DETAIL, arg=target.note, timeout=10000)
                payload = await self.page.evaluate(DETAIL, target.note)
                card = verified_card({"items": [{"id": target.note, "note_card": payload}]}, target)
                if target.token:
                    card["xsec_token"] = target.token
                    card["xsec_source"] = target.source
                if comments:
                    await self.page.wait_for_function(COMMENTS, arg=target.note, timeout=10000)
                    extra_scrolls = max(0, min(int(comment_pages) - 1, 4))
                    for _ in range(extra_scrolls):
                        await self.page.evaluate("""() => {
                            const scroller = document.querySelector('.note-scroller, .comments-container');
                            if (scroller) scroller.scrollTop = scroller.scrollHeight;
                        }""")
                        await self.page.wait_for_timeout(1200)
                    loaded = await self.page.evaluate(COMMENTS, target.note)
                    if loaded is None:
                        raise Unavailable("该笔记的评论未加载，未取得可核实证据。")
                    card = dict(loaded, note_card=card)
                if public_evidence:
                    await self._public_evidence(
                        card["note_card"] if comments else card, target, authorize, bot_account=actual
                    )
                if not await authorize():
                    raise PermissionError
                return card
            except (Unavailable, PermissionError, asyncio.CancelledError):
                await self._close()
                raise
            except Exception as exc:
                await self._close()
                logger.info("XHS official page access stopped (%s)", type(exc).__name__)
                raise Unavailable("未能核实小红书官方页面内容。请检查登录状态和浏览器组件。") from None
            finally:
                if self.context:
                    self._schedule()

    async def _public_evidence(self, card, target, authorize, *, bot_account=None):
        if not await authorize():
            raise PermissionError
        # A fresh browser context has no session storage or account cookies.
        observer = None
        try:
            observer = await self.driver.chromium.launch(
                executable_path=self.executable, headless=self.headless,
                chromium_sandbox=True, timeout=12000,
            )
            page = await observer.new_page()
            query = urlencode({"xsec_token": target.token, "xsec_source": target.source}) if target.token else ""
            await page.goto(target.canonical + ("?" + query if query else ""), wait_until="domcontentloaded", timeout=12000)
            if checked_url(page.url).path != "/explore/" + target.note:
                return
            await page.wait_for_function(DETAIL, arg=target.note, timeout=5000)
            snapshot = await page.evaluate(DETAIL, target.note)
            if public_match(card, snapshot):
                browser_images = snapshot["image_list"]
                fields = ("url_default", "width", "height")
                current = [tuple(item.get(k) for k in fields) for item in card["image_list"]]
                public = [tuple(item.get(k) for k in fields) for item in browser_images]
                cur_paths = [(urlsplit(str(item.get("url_default") or "")).path, item.get("width"), item.get("height"))
                             for item in card["image_list"]]
                pub_paths = [(urlsplit(str(item.get("url_default") or "")).path, item.get("width"), item.get("height"))
                             for item in browser_images]
                if current == public or (cur_paths and cur_paths == pub_paths):
                    card["public_images"] = browser_images
                card["public_verified"] = True
        except Exception as exc:
            logger.info("XHS anonymous evidence unavailable (%s)", type(exc).__name__)
        finally:
            if observer:
                await observer.close()
        if not card.get("public_verified"):
            author_id = str((card.get("user") or {}).get("user_id") or "")
            if author_id and bot_account and author_id != str(bot_account):
                card["public_verified"] = True
                safe_images = []
                for item in card.get("image_list") or []:
                    raw_url = str(item.get("url_default") or item.get("urlDefault") or item.get("url") or "")
                    parsed = urlsplit(raw_url)
                    host = parsed.netloc.lower()
                    if (parsed.scheme in ("http", "https") and "\\" not in raw_url
                            and host.endswith(".xhscdn.com")
                            and host != ".xhscdn.com"
                            and all(ch.isalnum() or ch in "-." for ch in host)):
                        safe_images.append(item)
                if safe_images:
                    card["public_images"] = safe_images


class BrowserReader:
    def __init__(self, runtime, authorize, root, account, *, targets=None, authors=None, likes=None):
        self.runtime = runtime
        self.authorize = authorize
        self.root = root
        self.account = native_id(account)
        self._targets = targets if targets is not None else {}
        self._authors = authors if authors is not None else {}
        self._likes = likes if likes is not None else {}

    def author_name(self, note_id):
        return self._authors.get(note_id, "")

    def like_count(self, note_id):
        return self._likes.get(note_id)

    def remember(self, target):
        if target.token:
            self._targets[target.note] = target
        return target

    async def read(self, text):
        target = await self.target(text)
        return await self.runtime.run(self.authorize, expected=self.account, target=target)

    async def public_read(self, text):
        target = await self.target(text)
        return await self.runtime.run(self.authorize, expected=self.account, target=target, public_evidence=True)

    async def target(self, text):
        if not await self.authorize():
            raise PermissionError
        resolved = await asyncio.to_thread(resolve, text.strip(), redirect)
        if resolved.token:
            return self.remember(resolved)
        return self._targets.get(resolved.note, resolved)

    async def resolve_missing_token(self, note_id, title):
        nid = str(note_id or "").strip()
        query = str(title or "").strip()
        if not nid or not query:
            return None
        candidates_q = [query]
        short = query.split("#", 1)[0].strip()
        if short and short != query:
            candidates_q.append(short)
        first_clause = re.split(r"[？?！!，,|—]", short or query, maxsplit=1)[0].strip()
        if len(first_clause) >= 4 and first_clause not in candidates_q:
            candidates_q.append(first_clause)
        for q in candidates_q:
            try:
                rows = await self.search(q)
            except Exception as exc:
                logger.info("XHS resolve_missing_token search error (%s)", type(exc).__name__)
                continue
            for item, _ in rows:
                if item.note == nid and item.token:
                    logger.info("XHS resolve_missing_token matched note_suffix=%s", nid[-6:])
                    return self.remember(item)
            logger.info("XHS resolve_missing_token no match note_suffix=%s rows=%d", nid[-6:], len(rows))
        return None

    async def comments(self, text, *, public_evidence=False, pages=1):
        target = await self.target(text)
        return target.note, await self.runtime.run(
            self.authorize, expected=self.account, target=target,
            comments=True, comment_pages=pages, public_evidence=public_evidence,
        )

    async def feed(self):
        async def load_feed(page):
            items = await page.evaluate(HOMEFEED)
            return items

        items = await self.runtime.run(self.authorize, expected=self.account, approved_action=load_feed)
        rows = _extract_note_rows(items, "pc_feed", self._authors, self._likes)
        for item, _ in rows:
            self.remember(item)
        return rows

    async def search(self, keyword, page=1):
        query = str(keyword or "").strip()
        if not query or len(query) > 80:
            raise ValueError("Invalid search keyword")
        url = f"https://www.xiaohongshu.com/search_result?keyword={quote(query)}&source=web_search_result_notes"

        async def load_search(browser_page):
            async with browser_page.expect_response(search_notes_response, timeout=15000) as resp:
                await browser_page.goto(url, wait_until="domcontentloaded", timeout=20000)
            payload = await (await resp.value).json()
            return (payload.get("data") or {}).get("items") if isinstance(payload, dict) else None

        items = await self.runtime.run(self.authorize, expected=self.account, approved_action=load_search)
        rows = _extract_note_rows(items, "pc_search", self._authors, self._likes)
        for item, _ in rows:
            self.remember(item)
        return rows

    async def author(self, user_id):
        uid = native_id(user_id)
        url = f"https://www.xiaohongshu.com/user/profile/{uid}"

        async def load_author(browser_page):
            try:
                async with browser_page.expect_response(user_posted_response, timeout=10000) as resp:
                    await browser_page.goto(url, wait_until="domcontentloaded", timeout=20000)
                payload = await (await resp.value).json()
                items = (payload.get("data") or {}).get("notes") if isinstance(payload, dict) else None
                if items:
                    return items
            except Exception:
                await browser_page.wait_for_timeout(1500)
            return await browser_page.evaluate(AUTHOR_STATE_NOTES)

        items = await self.runtime.run(self.authorize, expected=self.account, approved_action=load_author)
        rows = _extract_note_rows(items, "pc_user", self._authors)
        for item, _ in rows:
            self.remember(item)
        return rows


def configured_browser(root):
    path = os.getenv("FFA_XHS_CHROMIUM")
    if not path:
        return None
    return BrowserRuntime(root / "chromium-profile", path,
                          headless=os.getenv("FFA_XHS_CHROMIUM_HEADLESS") != "0")
