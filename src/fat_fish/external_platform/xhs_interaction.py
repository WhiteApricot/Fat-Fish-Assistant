"""Instance-local XHS notification and write journal. No I/O with the provider."""

from contextlib import contextmanager, closing
from dataclasses import asdict, dataclass, replace
import json
import sqlite3

from fat_fish.external_platform.xhs_interaction_evidence import native_id
from fat_fish.external_platform.xhs_interaction_policy import (
    Evidence, Inquiry, Intent, Policy, fingerprint,
)

__all__ = ["InteractionLedger", "Evidence", "Inquiry", "Intent", "Policy", "Page"]

DAY = 86400


@dataclass(frozen=True)
class Page:
    events: tuple[tuple[str, str], ...]
    next_cursor: str | None = None


class InteractionLedger:
    def __init__(self, path, bot):
        self.path = path
        self.bot = native_id(bot)
        with self.transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS xhs_policy(
                    bot TEXT PRIMARY KEY, config TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS xhs_stream(
                    bot TEXT, stream TEXT, head TEXT, PRIMARY KEY(bot,stream));
                CREATE TABLE IF NOT EXISTS xhs_event(
                    bot TEXT, note TEXT, cid TEXT, pending INTEGER,
                    PRIMARY KEY(bot,note,cid));
                CREATE TABLE IF NOT EXISTS xhs_action(
                    bot TEXT, op TEXT, action TEXT, note TEXT, author TEXT, parent TEXT,
                    target TEXT, body TEXT, mention TEXT, task TEXT, scope TEXT, revision INTEGER,
                    started INTEGER, state TEXT DEFAULT 'unknown', receipt TEXT, delivery TEXT,
                    PRIMARY KEY(bot,op), UNIQUE(bot,task), UNIQUE(bot,receipt));
                CREATE INDEX IF NOT EXISTS xhs_recent ON xhs_action(bot,started);
                CREATE TABLE IF NOT EXISTS xhs_preview(
                    bot TEXT, scope TEXT, category TEXT, token TEXT, payload TEXT,
                    expires INTEGER, PRIMARY KEY(bot,scope,category));
            """)

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    def _policy(self, db):
        row = db.execute("SELECT config FROM xhs_policy WHERE bot=?", (self.bot,)).fetchone()
        if not row:
            return Policy()
        values = json.loads(row["config"])
        return Policy(**{k: frozenset(v) if isinstance(v, list) else v for k, v in values.items()})

    def policy(self):
        with self.transaction() as db:
            return self._policy(db)

    def change(self, proposed):
        with self.transaction() as db:
            current = self._policy(db)
            if proposed.revision != current.revision:
                raise ValueError("stale interaction policy")
            updated = replace(proposed, revision=current.revision + 1)
            db.execute("INSERT OR REPLACE INTO xhs_policy VALUES(?,?)",
                       (self.bot, json.dumps(asdict(updated), default=sorted)))
            db.execute("DELETE FROM xhs_preview WHERE bot=?", (self.bot,))
            if (current.mode == "off" or updated.mode == "off"
                    or ("reply" in current.automatic) != ("reply" in updated.automatic)):
                db.execute("DELETE FROM xhs_stream WHERE bot=?", (self.bot,))
                db.execute("UPDATE xhs_event SET pending=0 WHERE bot=?", (self.bot,))
            db.execute("""UPDATE xhs_action SET delivery='cancelled'
                          WHERE bot=? AND action='outsource' AND delivery IS NULL""", (self.bot,))
            return updated

    def poll(self, stream, fetch_page, *, max_pages=20):
        reader = self._pages(stream, max_pages)
        try:
            cursor = next(reader)
            while True:
                cursor = reader.send(fetch_page(cursor))
        except StopIteration as end:
            return end.value

    async def poll_async(self, stream, fetch_page, *, max_pages=20):
        reader = self._pages(stream, max_pages)
        try:
            cursor = next(reader)
            while True:
                cursor = reader.send(await fetch_page(cursor))
        except StopIteration as end:
            return end.value

    def _pages(self, stream, max_pages):
        """Fetch newest first. Commit the new head only with all pending items."""
        key = self.bot, stream
        with self.transaction() as db:
            row = db.execute("SELECT head FROM xhs_stream WHERE bot=? AND stream=?", key).fetchone()
        head = row["head"] if row else None
        cursor = None
        visited = set()
        events = []
        for _ in range(max_pages):
            page = yield cursor
            for note, cid in page.events:
                if native_id(cid) == head:
                    break
                events.append((native_id(note), cid))
            else:
                cursor = page.next_cursor
                if cursor is not None and row:
                    if not cursor or cursor in visited:
                        raise ValueError("invalid notification cursor")
                    visited.add(cursor)
                    continue
            break
        else:
            raise ValueError("notification page limit exceeded")
        with self.transaction() as db:
            latest = db.execute("SELECT head FROM xhs_stream WHERE bot=? AND stream=?", key).fetchone()
            if latest != row:
                raise ValueError("concurrent notification poll")
            if row and head and not any(cid == head for _, cid in page.events):
                # No overlap could mean a truncated history. Never replay the entire feed.
                raise ValueError("missing notification boundary")
            db.execute("INSERT OR REPLACE INTO xhs_stream VALUES(?,?,?)",
                       (*key, events[0][1] if events else head))
            db.executemany("INSERT OR IGNORE INTO xhs_event VALUES(?,?,?,?)",
                           ((self.bot, note, cid, int(row is not None))
                            for note, cid in reversed(events)))
        return self.pending()

    def pending(self):
        with self.transaction() as db:
            return [tuple(r) for r in db.execute(
                "SELECT note,cid FROM xhs_event WHERE bot=? AND pending=1 ORDER BY rowid LIMIT 100",
                (self.bot,))]

    def ack(self, note, cid):
        with self.transaction() as db:
            db.execute("UPDATE xhs_event SET pending=0 WHERE bot=? AND note=? AND cid=?",
                       (self.bot, note, cid))

    def _within_budget(self, db, i, p, now, manual):
        if i.action in ("like", "favorite"):
            return not db.execute("""SELECT 1 FROM xhs_action WHERE bot=? AND note=?
                AND action=? AND state='unknown'""", (self.bot, i.note, i.action)).fetchone()
        recent = db.execute("""SELECT action,note,parent,target,started FROM xhs_action WHERE bot=?
            AND action IN ('comment','reply','outsource') AND started>?""",
                            (self.bot, now - max(p.cooldown, 7 * DAY))).fetchall()
        if sum(r["started"] > now - DAY for r in recent) >= p.daily_comments:
            return False
        if any(r["started"] > now - p.cooldown for r in recent):
            return False
        if i.action == "outsource":
            asks = [r for r in recent if r["action"] == "outsource" and r["started"] > now - DAY]
            return len(asks) < p.outsource_daily and not any(r["note"] == i.note for r in asks)
        if i.action == "reply":
            if db.execute("SELECT 1 FROM xhs_action WHERE bot=? AND note=? AND parent=?",
                          (self.bot, i.note, i.parent)).fetchone():
                return False
            if not manual and i.target not in p.owners:
                limit = p.known_limit if i.target in p.known else p.stranger_limit
                return sum(r["target"] == i.target and r["started"] > now - 7 * DAY
                           for r in recent) < limit
        if i.action == "comment" and not manual:
            return not db.execute("SELECT 1 FROM xhs_action WHERE bot=? AND note=? AND action='comment'",
                                  (self.bot, i.note)).fetchone()
        if i.action == "comment":
            return not db.execute("""SELECT 1 FROM xhs_action WHERE bot=? AND note=? AND
                action='comment' AND body=? AND state='unknown'""",
                (self.bot, i.note, fingerprint(i.body))).fetchone()
        return True

    def claim(self, intent, evidence, policy, now, *, approval=None, expected_policy=None):
        """Commit before submitting. An unknown outcome consumes quota and the operation ID."""
        i = intent
        if evidence.bot != self.bot or (approval is not None and approval != i.digest(self.bot)):
            return False
        manual = approval is not None
        stored = policy if expected_policy is None else expected_policy
        if replace(policy, owners=stored.owners, known=stored.known) != stored:
            return False
        if not stored.owners <= policy.owners or not stored.known <= policy.known:
            return False
        if not policy.permits(i, evidence, manual=manual):
            return False
        with self.transaction() as db:
            if stored != self._policy(db) or not self._within_budget(db, i, policy, now, manual):
                return False
            return db.execute("""INSERT OR IGNORE INTO xhs_action
                (bot,op,action,note,author,parent,target,body,mention,task,scope,revision,started)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (self.bot, i.operation, i.action, i.note, i.author, i.parent, i.target,
                 fingerprint(i.body), i.mention, i.inquiry.task if i.inquiry else None,
                 i.scope, i.revision, now)).rowcount == 1

    def operation(self, op, scope):
        with self.transaction() as db:
            return db.execute("SELECT * FROM xhs_action WHERE bot=? AND op=? AND scope=?",
                              (self.bot, op, scope)).fetchone()

    def pending_operations(self, action, scope):
        with self.transaction() as db:
            return [r["op"] for r in db.execute("""SELECT op FROM xhs_action WHERE bot=?
                AND scope=? AND action=? AND state='unknown' ORDER BY started DESC LIMIT 50""",
                (self.bot, scope, action))]

    def reconcile(self, operation, evidence, *, comment_id=None, created=None, visible=None):
        """created is the provider timestamp (epoch seconds) of the verified comment."""
        with self.transaction() as db:
            key = self.bot, operation
            row = db.execute("SELECT * FROM xhs_action WHERE bot=? AND op=?", key).fetchone()
            detail = evidence.detail
            if (not row or evidence.bot != self.bot or detail.id != row["note"]
                    or detail.author != row["author"]):
                raise ValueError("wrong XHS receipt")
            action = row["action"]
            state = row["state"]
            if action in ("like", "favorite"):
                if (evidence.liked if action == "like" else evidence.favorited) is True:
                    state = "verified"
            else:
                c = detail.comments.get(comment_id)
                if (not c or c.author != self.bot or fingerprint(c.body) != row["body"]
                        or c.parent != row["parent"] or c.target != row["target"]
                        or (c.parent and (not detail.valid_chain(c.parent)
                                         or detail.comments[c.parent].author != c.target
                                         or detail.roots[c.parent] != detail.roots[c.id]))
                        or type(created) is not int or not row["started"] <= created <= row["started"] + 300
                        or row["receipt"] not in (None, c.id)
                        or (row["mention"] and (c.id, row["mention"]) not in evidence.mentions)):
                    return state
                state = "public" if visible is True and evidence.public is True else "observed"
            db.execute("""UPDATE xhs_action SET state=?,receipt=?
                          WHERE bot=? AND op=?""", (state, comment_id, *key))
            return state

    def cancel(self, operation, scope):
        with self.transaction() as db:
            return bool(db.execute("""UPDATE xhs_action SET delivery='cancelled' WHERE bot=?
                AND op=? AND scope=? AND action='outsource' AND delivery IS NULL""",
                (self.bot, operation, scope)).rowcount)

    def take_answer(self, operation, scope, now, *, evidence=None, cid=None, created=None):
        """At most one delivery to the reauthorized source. Never execute the returned text."""
        with self.transaction() as db:
            key = self.bot, operation
            row = db.execute("SELECT * FROM xhs_action WHERE bot=? AND op=?", key).fetchone()
            if (not row or row["scope"] != scope or row["delivery"] or row["action"] != "outsource"
                    or row["revision"] != self._policy(db).revision):
                return None
            if now >= row["started"] + 900:
                status, text = "timeout", "点点未在时限内答复，请以已核实的材料为准。"
            else:
                if not evidence or evidence.bot != self.bot or evidence.public is not True:
                    return None
                d = evidence.detail
                reply = d.comments.get(cid)
                if (not reply or not d.valid_chain(cid) or d.id != row["note"]
                        or d.author != row["author"] or not row["receipt"]
                        or reply.author != row["mention"] or reply.target != self.bot
                        or reply.parent != row["receipt"] or type(created) is not int
                        or not row["started"] <= created <= now):
                    return None
                status, text = "claimed", "点点补充（外部线索，尚未核实）\n" + reply.body
            db.execute("UPDATE xhs_action SET delivery=? WHERE bot=? AND op=?", (status, *key))
            return text
