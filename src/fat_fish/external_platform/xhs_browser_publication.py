"""Owner-approved private image notes through the official creator form."""
from datetime import datetime, timezone
from hashlib import sha256
import re
from urllib.parse import urlsplit

from fat_fish.tasks.xhs_publication import Note, Work

from .xhs_auth import Unavailable
from .xhs_browser import BrowserReader
from .xhs_interaction_evidence import native_id

CREATOR = "https://creator.xiaohongshu.com"
EDITOR = CREATOR + "/publish/publish?target=image"
NOTE_MANAGER = CREATOR + "/new/note-manager"


def creator_identity(response):
    url = urlsplit(response.url)
    return (url.scheme, url.netloc, url.path) == (
        "https", "creator.xiaohongshu.com", "/api/galaxy/user/info") and response.ok


def creator_posted(response):
    url = urlsplit(response.url)
    return (url.scheme, url.netloc, url.path) == (
        "https", "creator.xiaohongshu.com", "/api/galaxy/v2/creator/note/user/posted") and response.ok


def parse_posted_work(account, row):
    nid = native_id(row["id"])
    stamp = row.get("visible_time")
    if isinstance(stamp, (int, float)) and stamp > 0:
        created_at = float(stamp / 1000 if stamp >= 10**12 else stamp)
    else:
        raw_time = str(row.get("time") or "").strip()
        try:
            created_at = datetime.strptime(raw_time, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            created_at = 0.0
    private = row.get("permission_code") == 1 or row.get("permission_msg") == "仅自己可见"
    visibility = "private" if private else "public"
    tab = row.get("tab_status")
    state = {1: "published", 2: "pending", 3: "rejected", 4: "rejected"}.get(tab, "unknown")
    title = str(row.get("display_title") or "").strip() or "无标题"
    body = str(row.get("desc") or "").strip()
    media = tuple(str(item.get("url") or "") for item in (row.get("images_list") or ()) if isinstance(item, dict))
    note = Note(title=title[:20], body=body[:1000], visibility=visibility, topics=(), original=False, ai=False)
    return Work(native_id=nid, account=account, created_at=created_at, note=note,
                media_ids=media, state=state, public_verified=False)


class BrowserPublisher(BrowserReader):
    def __init__(self, runtime, authorize, root, account):
        super().__init__(runtime, authorize, root, account)
        self.images = {}

    def can_publish(self, account, note):
        return (account == self.account and note.visibility == "private"
                and not note.ai and not note.original and not note.topics)

    async def upload(self, account, image):
        if account != self.account or not await self.authorize():
            raise PermissionError
        key = sha256(image).hexdigest()
        self.images[key] = image
        return key

    async def create_checked(self, account, note, media_ids, check, release):
        if not self.can_publish(account, note) or not media_ids:
            raise PermissionError
        images = [{"name": f"image-{i + 1}.png", "mimeType": "image/png", "buffer": self.images[key]}
                  for i, key in enumerate(media_ids)]

        async def create(page):
            async with page.expect_response(creator_identity, timeout=12000) as user:
                await page.goto(EDITOR, wait_until="domcontentloaded", timeout=15000)
            if native_id((await (await user.value).json())["data"]["userId"]) != account:
                raise PermissionError("Creator account differs")
            check()
            upload = page.locator("input.upload-input[type=file]")
            await upload.set_input_files(images, timeout=8000)
            title = page.get_by_placeholder("填写标题会有更多赞哦")
            await title.wait_for(timeout=20000)
            image_counter = page.get_by_text(f"{len(images)}/18", exact=True).filter(visible=True)
            await image_counter.wait_for(timeout=12000)
            dismiss = page.get_by_text("我知道了", exact=True).filter(visible=True)
            if await dismiss.count() == 1:
                await dismiss.click(timeout=3000)
            body = page.locator(".tiptap[contenteditable=true]")
            await title.fill(note.title, timeout=5000)
            await body.fill(note.body, timeout=5000)
            selection = page.locator(".d-select-description")
            visible = selection.filter(has_text=re.compile("^公开可见$"), visible=True)
            await visible.click(timeout=5000)
            privacy = page.get_by_text("仅自己可见", exact=True).filter(visible=True)
            await privacy.click(timeout=5000)
            selected = selection.filter(has_text=re.compile("^仅自己可见$"), visible=True)
            if (await selected.count() != 1
                    or await image_counter.count() != 1
                    or urlsplit(page.url).netloc != "creator.xiaohongshu.com"
                    or await title.input_value() != note.title
                    or (await body.inner_text()).strip() != note.body.strip()):
                raise Unavailable("创作表单字段或可见范围未通过复核。")
            submit = page.get_by_role("button", name="发布", exact=True).filter(visible=True)
            if await submit.count() != 1:
                raise Unavailable("创作者页面未显示可复核的发布控件（受管浏览器可能受平台限制），未提交。")
            await submit.click(trial=True, timeout=5000)
            if not await self.authorize():
                raise PermissionError
            release()
            # One native action. Any uncertainty after this point is reconciled without replay.
            await submit.click(timeout=5000)
            return None

        return await self.runtime.run(self.authorize, expected=account, approved_action=create)

    async def works(self, account, since):
        if account != self.account or not await self.authorize():
            raise PermissionError

        async def list_posted(page):
            async with page.expect_response(creator_identity, timeout=12000) as user, \
                       page.expect_response(creator_posted, timeout=15000) as posted:
                await page.goto(NOTE_MANAGER, wait_until="domcontentloaded", timeout=15000)
            if native_id((await (await user.value).json())["data"]["userId"]) != account:
                raise PermissionError("Creator account differs")
            return await (await posted.value).json()

        payload = await self.runtime.run(self.authorize, expected=account, approved_action=list_posted)
        rows = (payload.get("data") or {}).get("notes") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            return []
        results = []
        for row in rows:
            if not isinstance(row, dict) or not row.get("id"):
                continue
            try:
                work = parse_posted_work(account, row)
            except (KeyError, TypeError, ValueError):
                continue
            if work.created_at >= since - 60:
                results.append(work)
        return results
