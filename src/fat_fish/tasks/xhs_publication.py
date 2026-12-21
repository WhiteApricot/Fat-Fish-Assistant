"""Core-only, versioned image notes. The adapter supplies native write and read evidence."""
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import math
import re
from typing import Protocol

from fat_fish.external_platform.image_publication import (
    MAX_PUBLICATION_IMAGES, image_group_description, pack_images, prepare_publication_image, unpack_images,
)
from fat_fish.external_platform.publication import PublicationStore
from fat_fish.external_platform.publication_word import WordPublicationBody
from fat_fish.memory.reading_recall import active_refs

_ID = re.compile("[0-9a-f]{24}")
_WINDOW = 300


@dataclass(frozen=True)
class Scope:
    instance: str
    account: str
    owner: str
    session: str

    @property
    def key(self):
        if not all(asdict(self).values()) or not _ID.fullmatch(self.account):
            raise ValueError("Missing verified publishing identity")
        return "xhs:" + sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class Note:
    title: str
    body: str
    visibility: str = "private"
    topics: tuple[str, ...] = ()
    original: bool = False
    ai: bool = True

    def __post_init__(self):
        if (not self.title.strip() or len(self.title) > 20 or "\n" in self.title
                or self.visibility not in ("private", "public")
                or type(self.original) is not bool or type(self.ai) is not bool
                or len(self.body) + sum(len(t) + 2 for t in self.topics) > 1000
                or len(self.topics) > 10 or any(not re.fullmatch(r"[^#\s]{1,30}", t) for t in self.topics)
                or re.search(r"[\x00-\x09\x0b-\x1f\u202a-\u202e]", self.title + self.body)):
            raise ValueError("Invalid note fields")


@dataclass(frozen=True)
class Preview:
    scope: Scope
    operation: str
    version: int
    digest: str
    note: Note
    images: tuple[bytes, ...]

    @property
    def binding(self):
        return self.scope.key, self.operation, self.version, self.digest

    @property
    def editable(self):
        n = self.note
        before = f"小红书图文预览 · 版本 {self.version}\n标题 {n.title}\n正文\n"
        topics = " ".join("#" + t for t in n.topics) or "无"
        after = (f"\n正文结束\n话题 {topics}\n按所附顺序发布 {len(self.images)} 张，首图为封面"
                 f"\n原创声明 {'是' if n.original else '否'} · AI 声明 {'是' if n.ai else '否'}"
                 f"\n目标账号 {self.scope.account}\n可见范围 {'仅自己可见' if n.visibility == 'private' else '公开'}")
        return WordPublicationBody(self.operation, self.version, self.digest, before, n.body, after)

    @property
    def text(self):
        doc = self.editable
        return doc.before + doc.body + doc.after


@dataclass(frozen=True)
class Work:
    native_id: str
    account: str
    created_at: float
    note: Note
    media_ids: tuple[str, ...]
    state: str
    public_verified: bool = False


class Publisher(Protocol):
    async def upload(self, account: str, image: bytes) -> str: ...
    async def create(self, account: str, note: Note, media_ids: tuple[str, ...]) -> str | None: ...
    async def works(self, account: str, since: float) -> list[Work]: ...


@dataclass(frozen=True)
class Receipt:
    state: str
    native_id: str | None = None


def _note(payload):
    fields = payload["note"]
    return Note(**{**fields, "topics": tuple(fields["topics"])})


class XhsPublication:
    def __init__(self, store: PublicationStore, client: Publisher, authorize, *, bridge=None):
        self.store = store
        self.bridge = bridge
        self.client = client
        self.authorize = authorize
        with store._transaction() as db:
            db.executescript("""
                CREATE UNIQUE INDEX IF NOT EXISTS xhs_active_draft ON publication(owner)
                    WHERE json_extract(body, '$.kind')='xhs_note'
                      AND state IN ('draft','previewed','approved','unknown');
                CREATE TABLE IF NOT EXISTS xhs_dispatch (
                    id TEXT PRIMARY KEY, started REAL NOT NULL, media TEXT NOT NULL,
                    native_id TEXT, outcome TEXT NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS xhs_verified_note
                    ON xhs_dispatch(native_id) WHERE outcome IN ('private','public','rejected');
            """)
            db.execute("""UPDATE publication SET state='expired'
                WHERE json_extract(body,'$.kind')='xhs_note' AND state IN ('draft','previewed','approved')
                AND NOT EXISTS (SELECT 1 FROM publication_image_asset a
                                WHERE a.id=publication.id AND a.expires>?)""", (store.clock(),))

    def latest(self, scope):
        with self.store._transaction() as db:
            row = db.execute("""SELECT id FROM publication WHERE owner=?
                                AND json_extract(body,'$.kind')='xhs_note' ORDER BY rowid DESC LIMIT 1""",
                             (scope.key,)).fetchone()
            return row[0] if row else None

    def save(self, scope, operation, note, images, previous_version=0, *, reading_refs=None):
        if not 1 <= len(images) <= MAX_PUBLICATION_IMAGES:
            raise ValueError("Expected 1–3 pictures")
        images = tuple(prepare_publication_image(i) for i in images)
        packed = pack_images(images)
        body = {"kind": "xhs_note", "account": scope.account, "note": asdict(note),
                "media": image_group_description(packed)}
        version, digest = self.store.save(scope.key, operation, body, previous_version=previous_version,
                                          image=packed, reading_refs=reading_refs)
        return Preview(scope, operation, version, digest, note, images)

    def preview(self, scope, operation):
        draft = self.store.draft(scope.key, operation)
        if not draft or draft["payload"]["kind"] != "xhs_note":
            raise ValueError("No active draft")
        version, digest = draft["version"], draft["digest"]
        asset = self.store.image_asset(scope.key, operation, version, digest)
        if not asset or image_group_description(asset) != draft["payload"]["media"]:
            raise ValueError("Missing or changed pictures")
        return Preview(scope, operation, version, digest, _note(draft["payload"]), unpack_images(asset))

    def delivered(self, preview):
        if self.preview(preview.scope, preview.operation) != preview:
            return False
        with self.store._transaction() as db:
            return db.execute("""UPDATE publication SET state='previewed',expires=?
                WHERE owner=? AND id=? AND version=? AND digest=? AND state IN ('draft','previewed')""",
                              (self.store.clock() + 90, *preview.binding)).rowcount == 1

    def sources_active(self, preview):
        refs = self.store.reading_refs(*preview.binding[:3])
        return all(active_refs(self.bridge, url, items) for url, items in refs.items())

    def authorized(self, preview):
        return self.authorize(preview.scope, preview.note) and self.sources_active(preview)

    def cancel(self, preview):
        with self.store._transaction() as db:
            changed = db.execute("""UPDATE publication SET state='cancelled'
                WHERE owner=? AND id=? AND version=? AND digest=? AND state IN ('draft','previewed','approved')
                """, preview.binding).rowcount
            if changed:
                db.execute("PRAGMA secure_delete=ON")
                db.execute("DELETE FROM publication_image_asset WHERE id=?", (preview.operation,))
            return bool(changed)

    def _row(self, scope, operation):
        with self.store._transaction() as db:
            row = db.execute("""SELECT p.*,d.started,d.media,d.outcome,d.native_id FROM publication p
                                LEFT JOIN xhs_dispatch d USING(id)
                                WHERE owner=? AND id=? AND json_extract(body,'$.kind')='xhs_note'""",
                             (scope.key, operation)).fetchone()
            if not row:
                raise ValueError("Unknown operation")
            return row

    def status(self, scope, operation):
        row = self._row(scope, operation)
        if row["state"] in ("previewed", "approved") and row["expires"] <= self.store.clock():
            return Receipt("expired")
        return Receipt(row["outcome"] or row["state"], row["native_id"])

    async def confirm(self, preview, event):
        scope, op, note = preview.scope, preview.operation, preview.note
        row = self._row(scope, op)
        if row["state"] != "previewed" or row["expires"] <= self.store.clock():
            return self.status(scope, op)
        if self.preview(scope, op) != preview:
            raise ValueError("Expired preview")
        if not self.authorized(preview):
            raise PermissionError("No longer authorized")
        if not self.store.approve(*preview.binding, event, expires=row["expires"]):
            return self.status(scope, op)
        claimed = self.store.claim(*preview.binding, authorize=lambda: self.authorize(scope, note))
        if not claimed:
            return self.status(scope, op)

        def check():
            asset = self.store.image_asset(*preview.binding)
            if (not asset or unpack_images(asset) != preview.images or not self.authorized(preview)
                    or self.store.clock() >= row["expires"]):
                raise PermissionError("Publication authorization expired")

        media = []
        try:
            options = {}
            if note.topics and hasattr(self.client, "resolve_topics"):
                check()
                options["topics"] = await self.client.resolve_topics(note.topics)
            for image in preview.images:
                check()
                remote = await self.client.upload(scope.account, image)
                if not isinstance(remote, str) or not re.fullmatch(r"[\w./:-]{1,256}", remote):
                    raise ValueError("Invalid asset reference")
                media.append(remote)
            check()
        except BaseException:
            self.store.record_not_submitted(*preview.binding, "preflight")
            raise
        dispatched = False

        def release():
            nonlocal dispatched
            check()
            with self.store._transaction() as db:
                row = db.execute("""INSERT INTO xhs_dispatch
                    SELECT id, ?, ?, NULL, 'unknown' FROM publication
                    WHERE owner=? AND id=? AND version=? AND digest=? AND state='unknown' AND expires>?""",
                                 (self.store.clock(), json.dumps(media), *preview.binding, self.store.clock()))
                if not row.rowcount:
                    raise PermissionError("Creation window closed")
            dispatched = True

        if hasattr(self.client, "create_checked"):
            try:
                native = await self.client.create_checked(scope.account, note, tuple(media), check, release)
                if not dispatched:
                    raise RuntimeError("Creator returned without releasing the operation")
            except BaseException:
                if not dispatched:
                    self.store.record_not_submitted(*preview.binding, "preflight")
                raise
        else:
            release()
            native = await self.client.create(scope.account, note, tuple(media), **options)
        if native is not None and not _ID.fullmatch(native):
            raise ValueError("Invalid native note ID")
        with self.store._transaction() as db:
            db.execute("""UPDATE xhs_dispatch SET native_id=?, outcome='submitted'
                          WHERE id=? AND outcome='unknown' AND native_id IS NULL""", (native, op))
        return await self.reconcile(scope, op)

    async def reconcile(self, scope, operation):
        row = self._row(scope, operation)
        if row["state"] == "unknown" and row["started"] is None and row["expires"] <= self.store.clock():
            with self.store._transaction() as db:
                db.execute("""UPDATE publication SET state='not_submitted' WHERE id=? AND state='unknown'
                    AND NOT EXISTS (SELECT 1 FROM xhs_dispatch WHERE id=?)""", (operation, operation))
        if row["state"] != "unknown" or row["started"] is None:
            return self.status(scope, operation)
        start = row["started"]
        works = await self.client.works(scope.account, start - 5)
        matches = [w for w in works if w.account == scope.account and _ID.fullmatch(w.native_id)
                   and (not row["native_id"] or w.native_id == row["native_id"])
                   and math.isfinite(w.created_at) and start - 5 <= w.created_at <= start + _WINDOW
                   and w.note == _note(json.loads(row["body"])) and list(w.media_ids) == json.loads(row["media"])]
        state, native = "unknown", row["native_id"]
        if len(matches) == 1:
            work = matches[0]
            native = work.native_id
            if work.state in ("pending", "rejected"):
                state = work.state
            elif work.state == "published":
                if work.note.visibility == "private" and work.public_verified is False:
                    state = "private"
                elif work.note.visibility == "public":
                    state = "public" if work.public_verified is True else "published"
        with self.store._transaction() as db:
            changed = db.execute("""UPDATE xhs_dispatch SET outcome=?, native_id=?
                          WHERE id=? AND outcome=? AND native_id IS ?
                          AND outcome NOT IN ('public','private','rejected')""",
                       (state, native, operation, row["outcome"], row["native_id"]))
            if changed.rowcount and state in ("public", "private", "rejected"):
                db.execute("""UPDATE publication SET state=?, evidence=? WHERE id=? AND state='unknown'""",
                           ("failed" if state == "rejected" else "succeeded", f"xhs:{native}:{state}", operation))
        return self.status(scope, operation)
