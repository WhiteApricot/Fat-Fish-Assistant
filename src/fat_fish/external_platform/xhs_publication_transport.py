"""Creator endpoints for a verified account. Never infer public reach from owner reads."""
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from fat_fish.tasks.xhs_publication import Note, Work
from .xhs_auth import Unavailable
from .xhs_interaction_evidence import native_id


def _created(item):
    stamp = item.get("create_time", item.get("time"))
    if type(stamp) not in (float, int):
        return 0
    return stamp / 1000 if stamp >= 10**12 else stamp


def _work(item, card):
    note_id = native_id(item.get("note_id", item.get("id")))
    if note_id != card.get("note_id"):
        return None
    visibility = item.get("visibility")
    private = item.get("is_private")
    if type(private) is bool:
        if visibility is not None and visibility != ("private" if private else "public"):
            return None
        visibility = "private" if private else "public"
    state = item.get("status")
    if visibility not in ("private", "public") or state not in ("pending", "published", "rejected"):
        return None
    images = tuple(img.get("file_id") for img in card["image_list"])
    if not all(images) or not images:
        return None
    topics = tuple(tag["name"] for tag in card.get("tag_list", []) if tag.get("type") == "topic")
    note = Note(card["title"], card["desc"], visibility, topics, ai=False)
    return Work(note_id, native_id(card["user"]["user_id"]), _created(item), note, images, state,
                public_verified=card.get("public_verified") is True)


class PublicationTransport:
    def can_publish(self, account, note):
        return account == self.account and not note.ai and not note.original

    async def upload(self, account, image):
        if account != self.account:
            raise PermissionError("Account changed")
        permit = await self.call("get_upload_permit")
        file_id = permit["fileId"]
        if not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_./-]{0,255}", file_id) or ".." in file_id:
            raise ValueError("Invalid remote image ID")
        with TemporaryDirectory(dir=self.root) as folder:
            path = Path(folder) / "image.png"
            path.write_bytes(image)
            await self.call("upload_file", file_id, permit["token"], str(path), "image/png")
        return file_id

    async def resolve_topics(self, names):
        topics = []
        for name in names:
            result = await self.call("search_topics", name)
            candidates = result if isinstance(result, list) else result.get("topic_info_dtos", [])
            matches = {t["id"] for t in candidates if t.get("name") == name and t.get("id")}
            if len(matches) != 1:
                raise Unavailable("无法唯一核实笔记话题，未创建笔记。")
            topics.append({"id": matches.pop(), "name": name, "type": "topic"})
        return topics

    async def create(self, account, note, media_ids, *, topics=()):
        if (not self.can_publish(account, note) or not media_ids
                or tuple(t["name"] for t in topics) != note.topics):
            raise PermissionError("Unsupported note options")
        response = await self.call("create_image_note", note.title, note.body, list(media_ids),
                                   topics=topics, is_private=note.visibility == "private")
        if isinstance(response, dict):
            value = response.get("note_id") or response.get("id")
            if value:
                return native_id(value)
        return None

    async def works(self, account, since):
        if account != self.account:
            raise PermissionError("Account changed")
        works = []
        for page in range(3):
            data = await self.call("get_creator_note_list", page=page)
            rows = data.get("notes", data.get("note_list"))
            if not isinstance(rows, list):
                raise Unavailable("无法核验本人作品列表。")
            for item in rows:
                if not since <= _created(item) <= since + 305:
                    continue
                card = await self.read(native_id(item.get("note_id", item.get("id"))))
                work = _work(item, card)
                if work:
                    works.append(work)
            if not data.get("has_more"):
                return works
        raise Unavailable("作品匹配范围过大，请稍后对账。")
