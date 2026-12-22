"""Account-local XHS reading budget, public source index and delivery claims."""

from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import secrets
import sqlite3

from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId
from fat_fish.external_platform.xhs_interaction_evidence import native_id
from fat_fish.memory.experience import sensitive_information

DAY = 86400
CST = timezone(timedelta(hours=8))


def matches(text, terms):
    return any(term.casefold() in text.casefold() for term in terms)


@dataclass(frozen=True)
class Schedule:
    principal: str
    room: str
    revision: int = 0
    enabled: bool = False
    hour: int = 12
    budget: int = 30
    exclude: tuple = ()
    bot: tuple = ()
    mine: tuple = ()
    use_bot: bool = True
    use_mine: bool = True
    channel: str = ""
    send_hour: int = 18
    digest: str = ""
    digest_hour: int = 21
    interval: int = 1
    expiry: int = 0

    def __post_init__(self):
        if (not 0 <= self.budget <= 100 or not 1 <= self.interval <= 30
                or any(not 0 <= h < 24 for h in (self.hour, self.send_hour, self.digest_hour))
                or self.digest not in ("", "summary", "highlight", "both")
                or self.channel not in ("", "qq", "lark", "here")):
            raise ValueError("invalid exploration schedule")
        for field in ("mine", "bot", "exclude"):
            terms = tuple(getattr(self, field))
            if len(terms) > 32 or any(not term.strip() or len(term) > 50
                                      or sensitive_information(term) for term in terms):
                raise ValueError("invalid topic")
            object.__setattr__(self, field, terms)

    def event(self, now):
        platform, instance, bot, kind, peer, thread = json.loads(self.room)
        provider = ProviderId(platform, instance)
        if ChatKind(kind) != ChatKind.PRIVATE:
            raise ValueError("private grant required")
        room = Conversation(provider, bot, ChatKind.PRIVATE, peer, thread)
        return MessageEvent(room, Account(provider, peer), f"xhs-schedule-{now}", now, "")

    def due(self, now):
        dt = datetime.fromtimestamp(now, CST)
        day = dt.date().toordinal()
        jobs = []
        if self.enabled and self.budget and dt.hour == self.hour:
            jobs.append(("read", day))
        if self.channel and dt.hour == self.send_hour:
            jobs.append(("send", day))
        if (self.digest and dt.hour == self.digest_hour and day % self.interval == 0
                and (not self.expiry or now < self.expiry)):
            jobs.append(("digest", day))
        return jobs

    def interested(self, text):
        return not matches(text, self.exclude) and (not self.use_mine or not self.mine or matches(text, self.mine))


def version(card, expected):
    if (card.get("public_verified") is not True or native_id(card.get("note_id")) != expected
            or not isinstance(card.get("title"), str) or not card["title"].strip()
            or not isinstance(card.get("desc"), str) or not card["desc"].strip()
            or sensitive_information(card["title"]) or sensitive_information(card["desc"])):
        return None
    values = [expected, native_id(card["user"]["user_id"]), card["title"], card["desc"]]
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


class ExploreStore:
    def __init__(self, root, bot):
        self.path = root / "explore.sqlite3"
        self.bot = native_id(bot)
        with self.connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS preferences(
                    bot TEXT, principal TEXT, revision INTEGER, updated INTEGER, data TEXT,
                    PRIMARY KEY(bot,principal,revision));
                CREATE TABLE IF NOT EXISTS jobs(
                    bot TEXT, principal TEXT, kind TEXT, day INTEGER, result TEXT,
                    PRIMARY KEY(bot,principal,kind,day));
                CREATE TABLE IF NOT EXISTS reading(
                    bot TEXT, principal TEXT, note TEXT, started INTEGER, digest TEXT, title TEXT,
                    synopsis TEXT, PRIMARY KEY(bot,principal,note));
                CREATE INDEX IF NOT EXISTS recent_read ON reading(bot,principal,started);
                CREATE TABLE IF NOT EXISTS offer(
                    token TEXT PRIMARY KEY, bot TEXT, principal TEXT, note TEXT, created INTEGER,
                    channel TEXT, state TEXT);
                CREATE INDEX IF NOT EXISTS recent_offer ON offer(bot,principal,created);
            """)

    @contextmanager
    def connection(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    def settings(self):
        with self.connection() as db:
            return {r["principal"]: Schedule(**json.loads(r["data"])) for r in db.execute("""
                SELECT principal,data FROM preferences AS config WHERE bot=? AND revision=(
                    SELECT MAX(revision) FROM preferences WHERE bot=config.bot AND principal=config.principal)""",
                (self.bot,))}

    def save(self, p, now):
        with self.connection() as db:
            db.execute("INSERT INTO preferences VALUES(?,?,?,?,?)",
                       (self.bot, p.principal, p.revision, now, json.dumps(asdict(p))))

    def job(self, p, kind, day, result=None):
        key = self.bot, p.principal, kind, day
        with self.connection() as db:
            if result is None:
                return bool(db.execute("INSERT OR IGNORE INTO jobs VALUES(?,?,?,?,'处理中')", key).rowcount)
            db.execute("UPDATE jobs SET result=? WHERE bot=? AND principal=? AND kind=? AND day=?",
                       (result, *key))

    def latest(self, p, kind):
        with self.connection() as db:
            return db.execute("""SELECT day,result FROM jobs WHERE bot=? AND principal=?
                AND kind=? ORDER BY day DESC LIMIT 1""", (self.bot, p.principal, kind)).fetchone()

    def reserve(self, p, note, now):
        with self.connection() as db:
            key = self.bot, p.principal
            count = db.execute("SELECT COUNT(*) FROM reading WHERE bot=? AND principal=? AND started>?",
                               (*key, now - DAY)).fetchone()[0]
            if count >= p.budget:
                return False
            db.execute("DELETE FROM reading WHERE bot=? AND principal=? AND started<=?",
                       (*key, now - 31 * DAY))
            db.execute("""DELETE FROM reading WHERE bot=? AND principal=? AND started<=?
                AND digest IS NULL""", (*key, now - DAY))
            return bool(db.execute("INSERT OR IGNORE INTO reading(bot,principal,note,started) VALUES(?,?,?,?)",
                                   (*key, native_id(note), now)).rowcount)

    def finish(self, p, card, digest):
        with self.connection() as db:
            db.execute("UPDATE reading SET digest=?,title=?,synopsis=? WHERE bot=? AND principal=? AND note=?",
                       (digest, card["title"][:150], card["desc"][:350], self.bot, p.principal, card["note_id"]))

    def recent(self, p, since):
        with self.connection() as db:
            return db.execute("""SELECT * FROM reading WHERE bot=? AND principal=? AND started>?
                AND digest IS NOT NULL ORDER BY started DESC LIMIT 50""", (self.bot, p.principal, since)).fetchall()

    def offer(self, p, note, now):
        with self.connection() as db:
            db.execute("DELETE FROM offer WHERE created<=?", (now - 31 * DAY,))
            previous = db.execute("SELECT note FROM offer WHERE bot=? AND principal=? AND created>?",
                                  (self.bot, p.principal, now - DAY)).fetchall()
            if len(previous) >= 3 or any(r["note"] == note for r in previous):
                return None
            token = secrets.token_hex(8)
            db.execute("INSERT INTO offer VALUES(?,?,?,?,?,NULL,NULL)",
                       (token, self.bot, p.principal, note, now))
            return token

    def lookup(self, p, token, now):
        with self.connection() as db:
            return db.execute("""SELECT o.token,r.* FROM offer o JOIN reading r USING(bot,principal,note)
                WHERE o.bot=? AND o.principal=? AND o.created>? AND (o.token=? OR ?='')
                AND channel IS NULL ORDER BY created DESC LIMIT 1""",
                (self.bot, p.principal, now - DAY, token, token)).fetchone()

    def dispatch(self, p, token, channel, *, submitted=False):
        with self.connection() as db:
            if submitted:
                return db.execute("""UPDATE offer SET state='submitted' WHERE bot=? AND principal=?
                    AND token=? AND channel=?""", (self.bot, p.principal, token, channel)).rowcount
            return db.execute("""UPDATE offer SET channel=?,state='unknown'
                WHERE bot=? AND principal=? AND token=? AND channel IS NULL""",
                (channel, self.bot, p.principal, token)).rowcount
