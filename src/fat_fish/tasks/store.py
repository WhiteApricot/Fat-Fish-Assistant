"""Persistent queue primitives for bounded external read tasks."""

from contextlib import closing, contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
import re
import sqlite3
import time
from uuid import uuid4

from fat_fish.communication.model import key


class ShareQuotaExceeded(PermissionError):
    """The public share budget is fully reserved or already used."""


_READINESS_NAMESPACE = "ffa.system.dsh-readiness"
DEFAULT_EXPLORATION_ROUNDS = 2
DEFAULT_ASSISTANT_EXPLORATION_ROUNDS = 1
DEFAULT_EXPLORATION_VIDEOS = 3
MAX_EXPLORATION_VIDEOS = 6  # The pinned BiliWhale feed returns up to six ranked candidates.


def _exploration_plan_key(bot, kind):
    if kind == "assistant":
        return bot
    if kind == "owner":
        return f"owner:{bot}"
    raise ValueError("Invalid exploration schedule kind")


def _exploration_schedule_config(config):
    historical_attempts = config.pop("attempt_quota", None)
    if "videos_per_run" not in config and historical_attempts is not None:
        config["quota"] = historical_attempts
    config.setdefault("quota", 1)  # Earliest plans had a fixed single daily round.
    config.setdefault("videos_per_run", DEFAULT_EXPLORATION_VIDEOS)
    return config


@dataclass(frozen=True)
class Lease:
    task_id: str
    token: str
    payload: dict
    checkpoint: dict | None
    deadline: float
    runtime_readiness: bool = False


class TaskStore:
    """Fence every transition with a durable lease token."""

    def __init__(self, path, clock=time.time):
        self.path = path
        self.clock = clock
        with self.transaction() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS external_read_task (
                    id TEXT PRIMARY KEY, namespace TEXT NOT NULL, dedupe TEXT NOT NULL,
                    payload TEXT NOT NULL, priority INTEGER NOT NULL, created REAL NOT NULL,
                    ready REAL NOT NULL, expires REAL NOT NULL, state TEXT NOT NULL,
                    token TEXT, lease_until REAL, checkpoint TEXT, result TEXT,
                    UNIQUE(namespace, dedupe)
                )
            """)
            db.execute("""
                CREATE INDEX IF NOT EXISTS external_read_source
                ON external_read_task(json_extract(result,'$.source.url'))
                WHERE state='succeeded' AND json_extract(result,'$.status') IN ('partial','complete')
            """)
            db.execute("""CREATE TABLE IF NOT EXISTS external_explore_progress (
                namespace TEXT NOT NULL, bot TEXT NOT NULL, url TEXT NOT NULL,
                ready REAL NOT NULL, evidence TEXT NOT NULL, PRIMARY KEY(namespace,bot,url)
            )""")

            db.execute("""
                CREATE TABLE IF NOT EXISTS external_discovery_delivery (
                    task TEXT PRIMARY KEY, origin TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS external_discovery_screenshot (
                    task TEXT PRIMARY KEY, sha256 TEXT NOT NULL, jpeg BLOB NOT NULL
                )
            """)

            db.execute("""
                CREATE TABLE IF NOT EXISTS external_lease_owner (
                    token TEXT PRIMARY KEY, identity TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS external_lease_guard (
                    token TEXT NOT NULL, kind TEXT NOT NULL, address TEXT NOT NULL,
                    PRIMARY KEY(token, kind, address)
                )
            """)

            db.execute("""
                CREATE TABLE IF NOT EXISTS external_audio_dispatch (
                    task TEXT PRIMARY KEY
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS external_explore_plan (
                    bot TEXT PRIMARY KEY, revision INTEGER NOT NULL, enabled INTEGER NOT NULL, config TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS external_explore_day (
                    bot TEXT NOT NULL, local_day TEXT NOT NULL, PRIMARY KEY(bot, local_day)
                )
            """)
            db.execute("""CREATE TABLE IF NOT EXISTS external_explore_seen (
                bot TEXT NOT NULL, url TEXT NOT NULL, task TEXT NOT NULL, PRIMARY KEY(bot,url)
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS external_explore_read (
                bot TEXT NOT NULL, principal TEXT NOT NULL, url TEXT NOT NULL,
                PRIMARY KEY(bot,principal,url)
            )""")
            db.execute("""
                CREATE TABLE IF NOT EXISTS external_account_reply_poll (
                    account TEXT PRIMARY KEY, started REAL NOT NULL
                )
            """)

            db.execute("""
                CREATE TABLE IF NOT EXISTS external_reply_watch (
                    bot TEXT PRIMARY KEY, revision INTEGER NOT NULL, config TEXT,
                    last_poll REAL, offset INTEGER NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS external_reply_watch_seen (
                    bot TEXT NOT NULL, target TEXT NOT NULL, native_id TEXT NOT NULL,
                    task TEXT NOT NULL, expires REAL NOT NULL,
                    PRIMARY KEY(bot, target, native_id)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS external_recommendation (
                    recipient TEXT NOT NULL, target TEXT NOT NULL, token TEXT NOT NULL,
                    state TEXT NOT NULL, PRIMARY KEY(recipient, target)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS external_recommendation_plan (
                    recipient TEXT PRIMARY KEY, revision INTEGER NOT NULL, config TEXT
                )
            """)
            legacy_recommendation_day = any(
                row["name"] == "token" and row["pk"] == 0
                for row in db.execute("PRAGMA table_info(external_recommendation_day)")
            )
            if legacy_recommendation_day:
                db.execute("ALTER TABLE external_recommendation_day RENAME TO external_recommendation_day_legacy")
            db.execute("""
                CREATE TABLE IF NOT EXISTS external_recommendation_day (
                    recipient TEXT NOT NULL, local_day TEXT NOT NULL, token TEXT NOT NULL, reserved REAL NOT NULL,
                    PRIMARY KEY(recipient, local_day, token)
                )
            """)
            if legacy_recommendation_day:
                db.execute("INSERT INTO external_recommendation_day SELECT * FROM external_recommendation_day_legacy")
                db.execute("DROP TABLE external_recommendation_day_legacy")

            db.execute("""
                CREATE TABLE IF NOT EXISTS external_share_offer (
                    token TEXT PRIMARY KEY, recipient TEXT NOT NULL, evidence TEXT NOT NULL,
                    expires REAL NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS external_share_operation (
                    token TEXT PRIMARY KEY, channel TEXT NOT NULL, address TEXT NOT NULL,
                    state TEXT NOT NULL, created REAL NOT NULL, receipt TEXT
                )
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(external_share_operation)")}
            if "digest" not in columns:
                db.execute("ALTER TABLE external_share_operation ADD COLUMN digest TEXT")
            if "receipt_time" not in columns:
                db.execute("ALTER TABLE external_share_operation ADD COLUMN receipt_time INTEGER")
            if "mention_intent" not in columns:
                db.execute("ALTER TABLE external_share_operation ADD COLUMN mention_intent TEXT")
            self._settle_verified_recommendation_shares(db)


    def erase_recommendations(self, recipient):
        with self.transaction() as db:
            db.execute("DELETE FROM external_recommendation WHERE recipient=?", (recipient,))
            db.execute("DELETE FROM external_share_offer WHERE recipient=?", (recipient,))
            db.execute("UPDATE external_recommendation_plan SET revision=revision+1, config=NULL WHERE recipient=?",
                       (recipient,))
            db.execute("DELETE FROM external_recommendation_day WHERE recipient=?", (recipient,))

    def recommendation_plans(self, recipient=None):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            rows = (db.execute("SELECT recipient,revision,config FROM external_recommendation_plan WHERE config IS NOT NULL")
                    if recipient is None else db.execute("""
                        SELECT recipient,revision,config FROM external_recommendation_plan
                        WHERE recipient=? AND config IS NOT NULL
                    """, (recipient,)))
            return {owner: {"revision": revision, "config": json.loads(body)} for owner, revision, body in rows}

    def latest_recommendation_outcome(self, namespace, revision):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            row = db.execute("""
                SELECT state,result FROM external_read_task WHERE namespace=?
                  AND json_extract(payload,'$.recommendation.revision')=?
                ORDER BY created DESC, rowid DESC LIMIT 1
            """, (namespace, revision)).fetchone()
        return {"state": row[0], "result": json.loads(row[1]) if row[1] else {}} if row else None

    @staticmethod
    def _write_recommendation_plan(db, recipient, config):
        value = json.dumps(config, allow_nan=False) if config is not None else None
        db.execute("""
            INSERT INTO external_recommendation_plan VALUES (?, 1, ?)
            ON CONFLICT(recipient) DO UPDATE SET revision=revision+1, config=excluded.config
        """, (recipient, value))

    def set_recommendation_plan(self, recipient, config, *, authorize):
        with self.transaction() as db:
            if not authorize():
                raise PermissionError("Recommendation plan authorization changed")
            self._write_recommendation_plan(db, recipient, config)

    def save_daily_recommendation(self, bot, recipient, exploration, recommendation, *, authorize):
        if (exploration is None) != (recommendation is None):
            raise ValueError("Daily recommendation needs both exploration and delivery")
        with self.transaction() as db:
            if not authorize():
                raise PermissionError("Daily recommendation authorization changed")
            key = _exploration_plan_key(bot, "owner")
            revision = self._write_exploration_plan(db, key, exploration)
            if recommendation is not None:
                recommendation = {**recommendation, "trigger": "exploration", "owner_schedule_revision": revision}
            self._write_recommendation_plan(db, recipient, recommendation)

    def recommendation_exclusions(self, recipient):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            rows = db.execute("""
                SELECT target FROM external_recommendation
                WHERE recipient=? AND state IN ('submitted', 'unknown')
            """, (recipient,))
            return tuple(target for (target,) in rows)

    def recommendation_day_reserved(self, recipient, day, *, quota=1, slot_start=None):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            return self._recommendation_day_reserved(db, recipient, day, quota, slot_start)

    def _recommendation_day_reserved(self, db, recipient, day, quota, slot_start):
        daily, rolling, slot = db.execute("""
            SELECT count(CASE WHEN local_day=? THEN 1 END),
                   count(CASE WHEN reserved>? THEN 1 END),
                   count(CASE WHEN reserved>=? THEN 1 END)
            FROM external_recommendation_day WHERE recipient=?
        """, (day, self.clock() - 86400, slot_start, recipient)).fetchone()
        return max(daily, rolling) >= quota or slot > 0

    def claim_recommendation(self, recipient, target, day=None, *, quota=1, slot_start=None):
        token = uuid4().hex
        with self.transaction() as db:
            if day is not None and self._recommendation_day_reserved(db, recipient, day, quota, slot_start):
                return None
            if not db.execute("""
                INSERT INTO external_recommendation VALUES (?, ?, ?, 'unknown')
                ON CONFLICT(recipient,target) DO NOTHING
            """, (recipient, target, token)).rowcount:
                return None
            if day is not None:
                db.execute("DELETE FROM external_recommendation_day WHERE reserved<=?", (self.clock() - 2678400,))
                db.execute("INSERT INTO external_recommendation_day VALUES (?, ?, ?, ?)",
                           (recipient, day, token, self.clock()))
            return token

    def stage_scheduled_share(self, recipient, target, token, channel, evidence, *, delivery_text):
        if channel not in {"bilibili_dm", "bilibili_mention"}:
            raise ValueError("Invalid scheduled sharing channel")
        if "fresh_video" in evidence and (set(evidence) != {"bot", "fresh_video"}
                or evidence["fresh_video"] is not True):
            raise ValueError("Invalid fresh recommendation origin")
        if (not isinstance(delivery_text, str) or not 0 < len(delivery_text.encode()) <= 1200
                or len(delivery_text.encode("utf-16-le")) > 600):
            raise ValueError("Invalid scheduled recommendation text")
        body = json.dumps({**evidence, "scheduled_channel": channel, "delivery_text": delivery_text},
                          allow_nan=False)
        with self.transaction() as db:
            return db.execute("""
                INSERT INTO external_share_offer(token, recipient, evidence, expires)
                SELECT token, recipient, ?, ? FROM external_recommendation
                WHERE recipient=? AND target=? AND token=? AND state='unknown'
                ON CONFLICT(token) DO NOTHING
            """, (body, self.clock() + 1800, recipient, target, token)).rowcount == 1

    def settle_recommendation(self, recipient, target, token, *, submitted, share_evidence=None):
        with self.transaction() as db:
            if submitted:
                settled = db.execute("""
                    UPDATE external_recommendation SET state='submitted'
                    WHERE recipient=? AND target=? AND token=? AND state='unknown'
                """, (recipient, target, token)).rowcount == 1
                if settled and share_evidence is not None:
                    db.execute("DELETE FROM external_share_offer WHERE expires<=?", (self.clock(),))
                    db.execute("""
                        INSERT INTO external_share_offer VALUES (?, ?, ?, ?)
                        ON CONFLICT(token) DO UPDATE SET evidence=excluded.evidence,expires=excluded.expires
                    """, (token, recipient, json.dumps(share_evidence, allow_nan=False), self.clock() + 1800))
            else:
                released = db.execute("""
                    DELETE FROM external_recommendation
                    WHERE recipient=? AND target=? AND token=? AND state='unknown'
                """, (recipient, target, token)).rowcount
                if released:
                    db.execute("DELETE FROM external_recommendation_day WHERE recipient=? AND token=?",
                               (recipient, token))
                    db.execute("DELETE FROM external_share_offer WHERE recipient=? AND token=?", (recipient, token))

    def latest_share_token(self, recipient, *, pending_dm=False, pending_channel=None):
        if pending_dm:
            pending_channel = "bilibili_dm"
        if pending_channel not in {None, "bilibili_dm", "bilibili_mention"}:
            raise ValueError("Unsupported share reconciliation channel")
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            row = db.execute("""
                SELECT offer.token FROM external_share_offer AS offer
                JOIN external_recommendation AS rec USING(token,recipient)
                LEFT JOIN external_share_operation AS operation ON operation.token=offer.token
                WHERE offer.recipient=? AND offer.expires>? AND (
                  (rec.state='submitted' AND coalesce(json_extract(offer.evidence,'$.fresh_video'), 0)=0) OR (
                    rec.state='unknown' AND json_extract(offer.evidence,'$.scheduled_channel')=?
                  )
                ) AND (? IS NULL OR (operation.channel=? AND operation.state='unknown'))
                ORDER BY offer.expires DESC, offer.rowid DESC LIMIT 1
            """, (recipient, self.clock(), pending_channel, pending_channel, pending_channel)).fetchone()
        return row[0] if row else None

    def share_offer(self, token, recipient, *, scheduled_channel=None):
        if scheduled_channel not in {None, "bilibili_dm", "bilibili_mention"}:
            raise ValueError("Invalid scheduled sharing channel")
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            row = db.execute("""
                SELECT target,evidence,expires FROM external_share_offer AS offer
                JOIN external_recommendation AS rec USING(token,recipient)
                WHERE offer.token=? AND offer.recipient=? AND expires>? AND (
                  (rec.state='submitted' AND ? IS NULL AND coalesce(json_extract(offer.evidence,'$.fresh_video'), 0)=0) OR (
                    rec.state='unknown' AND json_extract(offer.evidence,'$.scheduled_channel')=?
                  )
                )
            """, (token, recipient, self.clock(), scheduled_channel, scheduled_channel)).fetchone()
        if row is None:
            return None
        evidence = json.loads(row[1])
        result = {"target": row[0], "evidence": evidence, "expires": row[2]}
        if scheduled_channel is not None:
            result["delivery_text"] = evidence.pop("delivery_text")
            evidence.pop("scheduled_channel")
        return result

    def claim_share(self, token, recipient, channel, address, *, digest=None, mention_intent=None, scheduled=False):
        with self.transaction() as db:
            if not db.execute("""
                SELECT 1 FROM external_share_offer AS offer JOIN external_recommendation AS rec USING(token,recipient)
                WHERE offer.token=? AND offer.recipient=? AND expires>? AND (
                  (rec.state='submitted' AND ?=0 AND coalesce(json_extract(offer.evidence,'$.fresh_video'), 0)=0) OR (
                    rec.state='unknown' AND ?=1 AND json_extract(offer.evidence,'$.scheduled_channel')=?
                  )
                )
            """, (token, recipient, self.clock(), scheduled, scheduled, channel)).fetchone():
                return False
            if db.execute("SELECT 1 FROM external_share_operation WHERE token=?", (token,)).fetchone():
                return False
            if channel == "bilibili_mention" and db.execute("""
                SELECT count(*) FROM external_share_operation
                WHERE channel=? AND state!='not_submitted' AND created>?
            """, (channel, self.clock() - 86400)).fetchone()[0] >= 3:
                raise ShareQuotaExceeded("Public share quota exhausted")
            db.execute("""
                INSERT INTO external_share_operation (token, channel, address, state, created, digest, mention_intent)
                VALUES (?, ?, ?, 'unknown', ?, ?, ?)
            """, (token, channel, address, self.clock(), digest, mention_intent))
            return True

    def share_state(self, token, channel, address):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            row = db.execute("""
                SELECT state FROM external_share_operation WHERE token=? AND channel=? AND address=?
            """, (token, channel, address)).fetchone()
        return row[0] if row else None

    def share_receipt(self, token, channel, address):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            return db.execute("""
                SELECT receipt, receipt_time FROM external_share_operation
                WHERE token=? AND channel=? AND address=? AND state='unknown'
                  AND receipt IS NOT NULL AND receipt_time IS NOT NULL
            """, (token, channel, address)).fetchone()

    def share_mention_receipt(self, token, recipient, peer, *, scheduled=False):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            return db.execute("""
                SELECT op.receipt, op.receipt_time, op.digest, op.mention_intent
                FROM external_share_operation AS op
                JOIN external_share_offer AS offer USING(token)
                JOIN external_recommendation AS rec USING(token,recipient)
                WHERE op.token=? AND offer.recipient=? AND offer.expires>? AND (
                  (rec.state='submitted' AND ?=0 AND coalesce(json_extract(offer.evidence,'$.fresh_video'), 0)=0) OR (
                    rec.state='unknown' AND ?=1 AND
                    json_extract(offer.evidence,'$.scheduled_channel')='bilibili_mention'
                  )
                ) AND op.channel='bilibili_mention' AND op.address=? AND op.state='unknown'
                  AND op.receipt IS NOT NULL AND op.receipt_time IS NOT NULL
                  AND op.digest IS NOT NULL AND op.mention_intent IS NOT NULL
            """, (token, recipient, self.clock(), scheduled, scheduled, peer)).fetchone()

    def finish_share(self, token, channel, address, state, *, receipt=None, receipt_time=None):
        if state not in {"unknown", "submitted", "not_submitted"}:
            raise ValueError("Invalid private share settlement")
        with self.transaction() as db:
            changed = db.execute("""
                UPDATE external_share_operation SET state=?, receipt=?, receipt_time=COALESCE(?, receipt_time)
                WHERE token=? AND channel=? AND address=? AND state='unknown'
            """, (state, receipt, receipt_time, token, channel, address)).rowcount == 1
            if changed and state == "submitted":
                self._settle_verified_recommendation_shares(db, token)
            return changed

    @staticmethod
    def _settle_verified_recommendation_shares(db, token=None):
        db.execute("""
            UPDATE external_recommendation AS rec SET state='submitted'
            WHERE rec.state='unknown' AND (? IS NULL OR rec.token=?)
              AND EXISTS (
                SELECT 1 FROM external_share_offer AS offer JOIN external_share_operation AS op USING(token)
                WHERE offer.token=rec.token AND offer.recipient=rec.recipient
                  AND op.channel IN ('bilibili_dm','bilibili_mention')
                  AND json_extract(offer.evidence,'$.scheduled_channel')=op.channel
                  AND op.state='submitted' AND op.receipt IS NOT NULL AND op.receipt_time IS NOT NULL
                  AND (op.channel='bilibili_dm' OR (op.digest IS NOT NULL AND op.mention_intent IS NOT NULL))
              )
        """, (token, token))

    def plan(self, bot, *, kind='assistant'):
        bot = _exploration_plan_key(bot, kind)
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            row = db.execute("SELECT revision, enabled, config FROM external_explore_plan WHERE bot=?",
                             (bot,)).fetchone()
            latest = db.execute("""
                SELECT id, state FROM external_read_task WHERE dedupe LIKE ? AND expires>?
                ORDER BY created DESC LIMIT 1
            """, (f"explore-day:{bot}:%", self.clock())).fetchone() if row else None
        if row is None:
            return None
        config = json.loads(row[2])
        if config or row[1]:
            config = _exploration_schedule_config(config)
        return {"revision": row[0], "enabled": bool(row[1]), "config": config, "latest": latest}

    @staticmethod
    def _write_exploration_plan(db, key, config):
        body = json.dumps(config or {}, sort_keys=True, allow_nan=False)
        return db.execute("""
            INSERT INTO external_explore_plan VALUES (?, 1, ?, ?)
            ON CONFLICT(bot) DO UPDATE SET revision=revision+1, enabled=excluded.enabled,
                 config=CASE WHEN excluded.enabled THEN excluded.config ELSE external_explore_plan.config END
            RETURNING revision
        """, (key, config is not None, body)).fetchone()[0]

    def save_plan(self, bot, config, *, authorize, kind='assistant'):
        key = _exploration_plan_key(bot, kind)
        with self.transaction() as db:
            if not authorize():
                raise PermissionError("Exploration plan authorization revoked")
            return self._write_exploration_plan(db, key, config)

    def admit_exploration_day(self, bot, revision, local_day, namespace, payload, expires, *, slot=0, kind='assistant'):
        bot = _exploration_plan_key(bot, kind)
        now = self.clock()
        if expires <= now:
            return False
        body = json.dumps(payload, sort_keys=True, allow_nan=False)
        with self.transaction() as db:
            plan = db.execute("""
                SELECT config FROM external_explore_plan WHERE bot=? AND revision=? AND enabled=1
            """, (bot, revision)).fetchone()
            if plan is None:
                return False
            quota = _exploration_schedule_config(json.loads(plan[0]))["quota"]
            if not 0 <= slot < quota:
                return False
            day_slot = local_day if slot == 0 else f"{local_day}#{slot}"
            used = db.execute("""
                SELECT count(*) FROM external_explore_day
                WHERE bot=? AND (local_day=? OR local_day LIKE ?)
            """, (bot, local_day, local_day + "#%")).fetchone()[0]
            if used >= quota or not db.execute("INSERT OR IGNORE INTO external_explore_day VALUES (?, ?)",
                                               (bot, day_slot)).rowcount:
                return False
            db.execute("""
                INSERT INTO external_read_task(id, namespace, dedupe, payload, priority,
                    created, ready, expires, state) VALUES (?, ?, ?, ?, 3, ?, ?, ?, 'queued')
            """, (uuid4().hex, namespace, f"explore-day:{bot}:{day_slot}", body, now, now, expires))
            return True

    def remember_exploration_read(self, bot, principal, url):
        from fat_fish.integrations.bilibili_read import resolve

        reference = resolve(url) if isinstance(url, str) else None
        if not bot or not principal or reference is None or reference.url != url or reference.kind not in {"video", "dynamic"}:
            raise ValueError("Invalid exploration read history")
        with self.transaction() as db:
            db.execute("INSERT OR IGNORE INTO external_explore_read VALUES (?,?,?)", (bot, principal, url))

    def _seen_exploration_sources(self, db, bot, principal, urls, task=None, *, explicit=False, refresh=False):
        if not urls:
            return set()
        values = ",".join("(?)" for _ in urls)
        rows = db.execute(f"""
            WITH candidate(url) AS (VALUES {values})
            SELECT candidate.url FROM candidate
            JOIN external_explore_seen seen ON seen.url=candidate.url AND seen.bot=?
            JOIN external_read_task r ON r.id=seen.task
            WHERE seen.task IS NOT ?
              AND (r.state IN ('leased','cancelling') OR (r.state='queued' AND r.expires>?)
                   OR (NOT ? AND r.state='succeeded' AND json_extract(r.result,'$.status')='complete'
                       AND (json_extract(r.result,'$.authentication') IS NOT 'verified_bot'
                            OR json_extract(r.payload,'$.principal')=?)))
            UNION
            SELECT candidate.url FROM candidate
            JOIN external_explore_read r ON r.url=candidate.url AND r.bot=? AND r.principal=?
            WHERE NOT ?
            UNION
            SELECT candidate.url FROM candidate
            JOIN external_read_task r ON json_extract(r.result,'$.source.url')=candidate.url
            WHERE r.id IS NOT ? AND NOT ? AND r.state='succeeded' AND json_extract(r.result,'$.status')='complete'
              AND (json_extract(r.result,'$.authentication') IS NOT 'verified_bot'
                   OR json_extract(r.payload,'$.principal')=?)
              AND (json_extract(r.payload,'$.exploration.bot')=?
                   OR (json_extract(r.payload,'$.exploration') IS NULL
                       AND json_extract(r.payload,'$.principal')=?
                       AND json_extract(r.payload,'$.platform_account')=?))
        """, (*urls, bot, task, self.clock(), refresh, principal, bot, principal, explicit, task, refresh, principal,
              bot, principal, key("bilibili", bot)))
        return {row[0] for row in rows}

    def exploration_seen_sources(self, bot, principal, urls):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            return self._seen_exploration_sources(db, bot, principal, tuple(dict.fromkeys(urls)))

    def exploration_source_seen(self, bot, principal, url, *, task=None, explicit=False, refresh=False):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            return bool(self._seen_exploration_sources(
                db, bot, principal, (url,), task, explicit=explicit, refresh=refresh,
            ))

    def reserve_exploration_source(self, bot, url, task, *, principal=None, explicit=False, refresh=False):
        with self.transaction() as db:
            if self._seen_exploration_sources(db, bot, principal, (url,), task, explicit=explicit, refresh=refresh):
                return False
            db.execute("""
                INSERT INTO external_explore_seen VALUES (?,?,?)
                ON CONFLICT(bot,url) DO UPDATE SET task=excluded.task
            """, (bot, url, task))
            return True

    def resumable_exploration_parts(self, task, bot, url):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            row = db.execute("""
                SELECT prior.evidence FROM external_explore_progress prior
                JOIN external_read_task current ON prior.namespace=current.namespace
                WHERE current.id=? AND prior.url=? AND prior.bot=? AND prior.ready>=?
            """, (task, url, bot, self.clock() - 1800)).fetchone()
        return json.loads(row[0]) if row else {}

    def reply_watch(self, bot):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            row = db.execute("SELECT revision,config,offset FROM external_reply_watch WHERE bot=?", (bot,)).fetchone()
        if row is None:
            return None
        revision, config, offset = row
        return {"revision": revision, "config": json.loads(config) if config else None, "offset": offset}

    def save_reply_watch(self, bot, config, *, authorize):
        body = json.dumps(config, allow_nan=False) if config is not None else None
        with self.transaction() as db:
            if not authorize():
                raise PermissionError("Reply watch authorization changed")
            db.execute("""
                INSERT INTO external_reply_watch VALUES (?, 1, ?, NULL, 0)
                ON CONFLICT(bot) DO UPDATE SET revision=revision+1,config=excluded.config,offset=0
            """, (bot, body))

    def admit_reply_watch(self, bot, revision, offset, namespace, payload, expires):
        now = self.clock()
        if now >= expires:
            return False
        with self.transaction() as db:
            if db.execute("""
                SELECT 1 FROM external_read_task
                WHERE state IN ('queued','leased','cancelling') AND expires>?
                  AND json_extract(payload, '$.reply_watch.bot')=? LIMIT 1
            """, (now, bot)).fetchone():
                return False
            if not db.execute("""
                UPDATE external_reply_watch SET last_poll=?,offset=offset+1
                WHERE bot=? AND revision=? AND offset=? AND config IS NOT NULL
                  AND (last_poll IS NULL OR last_poll<=?)
            """, (now, bot, revision, offset, now - 900)).rowcount:
                return False
            db.execute("""
                INSERT INTO external_read_task(id,namespace,dedupe,payload,priority,created,ready,expires,state)
                VALUES (?, ?, ?, ?, 3, ?, ?, ?, 'queued')
            """, (uuid4().hex, namespace, payload["message"], json.dumps(payload, allow_nan=False), now, now, expires))
            return True

    def start_reply_watch_poll(self, lease, bot, revision):
        now = self.clock()
        with self.transaction() as db:
            return db.execute("""
                UPDATE external_reply_watch SET last_poll=?
                WHERE bot=? AND revision=? AND config IS NOT NULL AND EXISTS (
                    SELECT 1 FROM external_read_task WHERE id=? AND token=? AND state='leased'
                      AND lease_until>? AND expires>?
                )
            """, (now, bot, revision, lease.task_id, lease.token, now, now)).rowcount == 1

    def account_reply_poll_delay(self, lease, account, *, interval=300):
        """Atomically reserve an actual account poll or return seconds until it can start."""
        now = self.clock()
        with self.transaction() as db:
            if not db.execute("""
                SELECT 1 FROM external_read_task WHERE id=? AND token=? AND state='leased'
                    AND lease_until>? AND expires>?
            """, (lease.task_id, lease.token, now, now)).fetchone():
                return None
            row = db.execute("SELECT started FROM external_account_reply_poll WHERE account=?", (account,)).fetchone()
            if row is not None and (delay := row[0] + interval - now) > 0:
                return delay
            db.execute("""
                INSERT INTO external_account_reply_poll VALUES (?, ?)
                ON CONFLICT(account) DO UPDATE SET started=excluded.started
            """, (account, now))
            return 0

    def remember_watch_candidate(self, lease, bot, target, native_id):
        now = self.clock()
        with self.transaction() as db:
            if not db.execute("""
                SELECT 1 FROM external_read_task WHERE id=? AND token=? AND state='leased'
                AND lease_until>? AND expires>?
            """, (lease.task_id, lease.token, now, now)).fetchone():
                return False
            db.execute("DELETE FROM external_reply_watch_seen WHERE expires<=?", (now,))
            db.execute("INSERT OR IGNORE INTO external_reply_watch_seen VALUES (?, ?, ?, ?, ?)",
                       (bot, target, native_id, lease.task_id, now + 86_400))
            row = db.execute("""
                SELECT task FROM external_reply_watch_seen WHERE bot=? AND target=? AND native_id=?
            """, (bot, target, native_id)).fetchone()
            return row["task"] == lease.task_id

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    def submit(self, namespace, dedupe, payload, *, priority, expires, discovery_origin=None):
        now = self.clock()
        if not namespace or not dedupe or expires <= now or priority not in {1, 2, 3}:
            raise ValueError("Invalid task admission")
        if discovery_origin is not None and (not isinstance(discovery_origin, str)
                or len(discovery_origin) > 300 or any(char in discovery_origin for char in "\r\n")):
            raise ValueError("Invalid discovery reply origin")
        body = json.dumps(payload, sort_keys=True, allow_nan=False)
        with self.transaction() as db:
            inserted = db.execute("""
                INSERT INTO external_read_task(id, namespace, dedupe, payload, priority,
                    created, ready, expires, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued')
                ON CONFLICT(namespace, dedupe) DO NOTHING
            """, (uuid4().hex, namespace, dedupe, body, priority, now, now, expires)).rowcount
            row = db.execute("SELECT id, payload FROM external_read_task WHERE namespace=? AND dedupe=?",
                             (namespace, dedupe)).fetchone()
            if row["payload"] != body:
                raise ValueError("Task dedupe key already identifies another payload")
            if inserted and discovery_origin is not None:
                db.execute("INSERT INTO external_discovery_delivery(task,origin) VALUES (?,?)",
                           (row["id"], discovery_origin))
            return row["id"]

    def discovery_reply_origin(self, task_id):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            row = db.execute("""
                SELECT origin FROM external_discovery_delivery d JOIN external_read_task t ON d.task=t.id
                WHERE t.id=? AND t.expires>? AND t.state IN ('queued','leased','succeeded','failed')
            """, (task_id, self.clock())).fetchone()
        return row[0] if row else None

    def submit_exploration_items(self, lease, items):
        """Fan out one admitted exploration round without taking another daily slot."""
        now = self.clock()
        with self.transaction() as db:
            parent = db.execute("""
                SELECT namespace, priority, expires FROM external_read_task
                WHERE id=? AND token=? AND state='leased' AND lease_until>? AND expires>?
            """, (lease.task_id, lease.token, now, now)).fetchone()
            if parent is None:
                return False
            for index, (target, empty_catalog, *topic) in enumerate(items):
                plan = {**lease.payload["exploration"], "videos_per_run": 1,
                        "batch_parent": lease.task_id, "batch_target": target, "no_public_track": empty_catalog}
                if topic:
                    plan["topic"] = topic[0]
                    plan.pop("topics", None)
                seed = {**lease.payload, "target": target, "exploration": plan}
                body = json.dumps(seed, sort_keys=True, allow_nan=False)
                db.execute("""
                    INSERT INTO external_read_task(id, namespace, dedupe, payload, priority,
                        created, ready, expires, state) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued')
                    ON CONFLICT(namespace, dedupe) DO NOTHING
                """, (uuid4().hex, parent["namespace"], f"explore-item:{lease.task_id}:{index}", body,
                      parent["priority"], now, now, parent["expires"]))
        return True

    def exploration_item_results(self, parent):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            rows = db.execute("""
                SELECT t.state, t.result FROM external_read_task t JOIN external_read_task p
                    ON t.namespace=p.namespace WHERE p.id=? AND t.dedupe LIKE ? ORDER BY t.dedupe
            """, (parent, f"explore-item:{parent}:%")).fetchall()
        return tuple((state, json.loads(result) if result else {}) for state, result in rows)

    def pending_discovery_replies(self):
        now = self.clock()
        with self.transaction() as db:
            db.execute("""
                DELETE FROM external_discovery_delivery
                WHERE NOT EXISTS (
                    SELECT 1 FROM external_read_task t WHERE t.id=external_discovery_delivery.task
                    AND t.expires>? AND t.state NOT IN ('cancelled','expired')
                )
            """, (now,))
            db.execute("""
                DELETE FROM external_discovery_screenshot
                WHERE task NOT IN (SELECT task FROM external_discovery_delivery)
            """)
            rows = db.execute("""
                SELECT t.id,t.namespace,t.payload FROM external_discovery_delivery d JOIN external_read_task t ON d.task=t.id
                WHERE t.state IN ('succeeded','failed') AND t.expires>?
                ORDER BY t.created,t.rowid LIMIT 16
            """, (now,)).fetchall()
        return [(row["id"], row["namespace"], json.loads(row["payload"])) for row in rows]

    def finish_discovery_reply(self, task_id):
        with self.transaction() as db:
            db.execute("DELETE FROM external_discovery_delivery WHERE task=?", (task_id,))
            db.execute("DELETE FROM external_discovery_screenshot WHERE task=?", (task_id,))

    def discovery_screenshot(self, task_id, namespace):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            row = db.execute("""
                SELECT a.sha256,a.jpeg FROM external_discovery_screenshot a
                JOIN external_discovery_delivery d ON a.task=d.task JOIN external_read_task t ON a.task=t.id
                WHERE t.id=? AND t.namespace=? AND t.expires>? AND t.state='succeeded'
            """, (task_id, namespace, self.clock())).fetchone()
        if row is None or sha256(row[1]).hexdigest() != row[0]:
            return None
        return row[1]

    def completed_exploration_videos(self, bot):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            rows = db.execute("""
                SELECT json_extract(result, '$.source.native_id') FROM external_read_task
                WHERE state='succeeded' AND json_extract(payload, '$.exploration.bot')=?
                AND json_extract(result, '$.status')='complete'
                AND json_extract(result, '$.authentication')='anonymous'
                AND json_extract(result, '$.source.kind')='video'
                ORDER BY created DESC LIMIT 128
            """, (bot,))
            reserved = db.execute("""SELECT substr(s.url, length('https://www.bilibili.com/video/')+1)
                FROM external_explore_seen s JOIN external_read_task r ON r.id=s.task
                WHERE s.bot=? AND s.url LIKE 'https://www.bilibili.com/video/BV%'
                AND (r.state IN ('leased','cancelling') OR (r.state='queued' AND r.expires>?)
                     OR (r.state='succeeded' AND json_extract(r.result,'$.status')='complete'
                         AND json_extract(r.result,'$.authentication') IS NOT 'verified_bot'))
                ORDER BY s.rowid DESC LIMIT 4096""", (bot, self.clock()))
            return tuple(dict.fromkeys(value for value, in (*rows, *reserved)
                        if isinstance(value, str) and re.fullmatch(r"BV[0-9A-Za-z]{10}", value)))

    def schedule_readiness(self):
        now = self.clock()
        generation = uuid4().hex
        payload = json.dumps({"startup_generation": generation})
        with self.transaction() as db:
            scheduled = db.execute("""
                INSERT INTO external_read_task(id, namespace, dedupe, payload, priority,
                    created, ready, expires, state)
                VALUES (?, ?, 'startup', ?, 1, ?, ?, ?, 'queued')
                ON CONFLICT(namespace, dedupe) DO UPDATE SET
                    created=excluded.created, ready=excluded.ready, expires=excluded.expires,
                    payload=excluded.payload, state='queued', checkpoint=NULL, result=NULL
                WHERE external_read_task.state NOT IN ('leased', 'cancelling')
            """, (generation, _READINESS_NAMESPACE, payload, now, now, now + 180)).rowcount
        return generation if scheduled else None

    def retry_readiness(self, generation, *, delay):
        """Consume the retry right of this startup's settled failure."""
        now = self.clock()
        with self.transaction() as db:
            return bool(db.execute("""
                UPDATE external_read_task SET state='queued', ready=?, expires=?, payload='{}', result=NULL
                WHERE namespace=? AND dedupe='startup' AND payload=? AND state='failed' AND expires>?
            """, (now + delay, now + delay + 180, _READINESS_NAMESPACE,
                  json.dumps({"startup_generation": generation}), now)).rowcount)

    def cancel_readiness(self):
        with self.transaction() as db:
            db.execute("""
                UPDATE external_read_task SET state=CASE WHEN state='queued' THEN 'cancelled' ELSE 'cancelling' END
                WHERE namespace=? AND state IN ('queued', 'leased')
            """, (_READINESS_NAMESPACE,))

    def claim(self, lease_seconds, *, worker=None, readiness_seconds=None, select_lease_seconds=None,
              defer_background=False):
        if lease_seconds <= 0 or (readiness_seconds is not None and not 0 < readiness_seconds <= 180):
            raise ValueError("Lease must have a bounded positive lifetime")
        now = self.clock()
        with self.transaction() as db:
            db.execute("""
                UPDATE external_read_task SET state='expired', checkpoint=NULL
                WHERE state='queued' AND expires<=?
            """, (now,))
            if db.execute("SELECT 1 FROM external_read_task WHERE state IN ('leased','cancelling') LIMIT 1").fetchone():
                return None
            row = db.execute("""
                SELECT * FROM external_read_task WHERE state='queued' AND ready<=?
                  AND (? OR namespace!=?)
                  AND (NOT ? OR priority<3)
                ORDER BY (namespace=?) DESC, max(1, priority - cast((? - created) / 300 AS INTEGER)), created, id
                LIMIT 1
            """, (now, readiness_seconds is not None, _READINESS_NAMESPACE, defer_background,
                  _READINESS_NAMESPACE, now)).fetchone()
            if not row:
                return None
            token = uuid4().hex
            readiness = row["namespace"] == _READINESS_NAMESPACE
            payload = json.loads(row["payload"])
            checkpoint = json.loads(row["checkpoint"]) if row["checkpoint"] else None
            if readiness:
                selected_seconds = readiness_seconds
            elif select_lease_seconds is None:
                selected_seconds = lease_seconds
            else:
                selected_seconds = select_lease_seconds(payload, checkpoint)
                if not 0 < selected_seconds < 300:
                    raise ValueError("Selected lease must have a bounded positive lifetime")
            deadline = min(now + selected_seconds, row["expires"])
            db.execute("UPDATE external_read_task SET state='leased', token=?, lease_until=? WHERE id=?",
                       (token, deadline, row["id"]))
            if worker is not None:
                db.execute("INSERT INTO external_lease_owner VALUES (?, ?)", (token, json.dumps(worker, allow_nan=False)))
            return Lease(row["id"], token, payload, checkpoint, deadline, runtime_readiness=readiness)

    def record_guard(self, lease, kind, address):
        with self.transaction() as db:
            if not db.execute("""
                SELECT 1 FROM external_read_task WHERE id=? AND token=? AND state='leased' AND lease_until>?
            """, (lease.task_id, lease.token, self.clock())).fetchone():
                raise PermissionError("Lease no longer owns subprocess admission")
            db.execute("INSERT OR IGNORE INTO external_lease_guard VALUES (?, ?, ?)", (lease.token, kind, address))

    def expired_execution(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            row = db.execute("""
                SELECT id,external_read_task.token,lease_until,identity FROM external_read_task
                JOIN external_lease_owner USING(token)
                WHERE state IN ('leased','cancelling') AND lease_until<=?
            """, (self.clock(),)).fetchone()
            if row is None:
                return None
            guards = db.execute("""
                SELECT kind,address FROM external_lease_guard WHERE token=? ORDER BY kind,address
            """, (row["token"],)).fetchall()
        return Lease(row["id"], row["token"], {}, None, row["lease_until"]), json.loads(row["identity"]), tuple(guards)

    @staticmethod
    def _clear_supervision(db, token):
        db.execute("DELETE FROM external_lease_owner WHERE token=?", (token,))
        db.execute("DELETE FROM external_lease_guard WHERE token=?", (token,))

    def finish(self, lease, *, state, document, delay=0, screenshot=None):
        if state not in {"queued", "succeeded", "failed"} or delay < 0:
            raise ValueError("Invalid completion")
        now = self.clock()
        progress = document.get("subtitle_resume") if state == "succeeded" else None
        body = json.dumps({key: value for key, value in document.items() if key != "subtitle_resume"}
                          if progress else document, allow_nan=False)
        if screenshot is not None:
            from fat_fish.external_platform.bili_media import MAX_SCREENSHOT_BYTES

            if (state != "succeeded" or "screenshot" not in lease.payload
                    or document.get("status") != "screenshot" or not isinstance(screenshot, bytes)
                    or not 5 <= len(screenshot) <= MAX_SCREENSHOT_BYTES):
                raise ValueError("Invalid task screenshot attachment")
        with self.transaction() as db:
            if self._settle_cancelled(db, lease):
                return True
            changed = db.execute("""
                UPDATE external_read_task SET state=?, ready=?, token=NULL, lease_until=NULL,
                    checkpoint=CASE WHEN ?='queued' THEN ? ELSE NULL END,
                    result=CASE WHEN ?!='queued' THEN ? ELSE NULL END
                WHERE id=? AND token=? AND state='leased' AND lease_until>?
            """, (state, now + delay, state, body, state, body, lease.task_id, lease.token, now)).rowcount == 1
            if changed:
                if state == "succeeded" and (bot := lease.payload.get("exploration", {}).get("bot")):
                    source = document.get("source", {})
                    if target := source.get("url"):
                        db.execute("DELETE FROM external_explore_progress WHERE ready<?", (now - 1800,))
                        if progress:
                            db.execute("""INSERT INTO external_explore_progress
                                SELECT namespace, ?, ?, ?, ? FROM external_read_task WHERE id=?
                                ON CONFLICT(namespace,bot,url) DO UPDATE SET
                                    ready=excluded.ready,evidence=excluded.evidence
                            """, (bot, target, now, json.dumps(progress, allow_nan=False), lease.task_id))
                        elif document.get("status") == "complete":
                            db.execute("""DELETE FROM external_explore_progress WHERE bot=? AND url=?
                                AND namespace=(SELECT namespace FROM external_read_task WHERE id=?)
                            """, (bot, target, lease.task_id))
                if screenshot is not None:
                    db.execute("""
                        INSERT INTO external_discovery_screenshot (task,sha256,jpeg)
                        SELECT task,?,? FROM external_discovery_delivery WHERE task=?
                    """, (sha256(screenshot).hexdigest(), screenshot, lease.task_id))
                self._clear_supervision(db, lease.token)
            return changed

    def _settle_cancelled(self, db, lease):
        changed = db.execute("""
            UPDATE external_read_task SET state='cancelled', token=NULL, lease_until=NULL,
                checkpoint=NULL, result=NULL WHERE id=? AND token=? AND state='cancelling'
        """, (lease.task_id, lease.token)).rowcount == 1
        if changed:
            self._clear_supervision(db, lease.token)
        return changed

    def recover(self, lease):
        """Call only after the supervisor has confirmed the leased execution stopped."""
        now = self.clock()
        with self.transaction() as db:
            if self._settle_cancelled(db, lease):
                return True
            changed = db.execute("""
                UPDATE external_read_task SET state=CASE WHEN expires<=? THEN 'expired' ELSE 'queued' END,
                    checkpoint=CASE WHEN expires<=? THEN NULL ELSE checkpoint END,
                    token=NULL, lease_until=NULL WHERE id=? AND token=? AND state='leased'
            """, (now, now, lease.task_id, lease.token)).rowcount == 1
            if changed:
                self._clear_supervision(db, lease.token)
            return changed

    def cancel(self, namespace, task_id):
        """Cancel queued work or an undelivered result in the same namespace."""
        with self.transaction() as db:
            dropped = db.execute("""
                DELETE FROM external_discovery_delivery
                WHERE task=? AND EXISTS (SELECT 1 FROM external_read_task WHERE id=? AND namespace=?)
            """, (task_id, task_id, namespace)).rowcount
            stopped = db.execute("""
                UPDATE external_read_task
                SET state=CASE WHEN state='queued' THEN 'cancelled' ELSE 'cancelling' END,
                    checkpoint=NULL, result=NULL
                WHERE id=? AND namespace=? AND state IN ('queued','leased','cancelling')
            """, (task_id, namespace)).rowcount
            batch_stopped = db.execute("""
                UPDATE external_read_task
                SET state=CASE WHEN state='queued' THEN 'cancelled' ELSE 'cancelling' END,
                    checkpoint=NULL, result=NULL
                WHERE namespace=? AND json_extract(payload,'$.exploration.batch_parent')=?
                    AND state IN ('queued','leased','cancelling')
            """, (namespace, task_id)).rowcount
            return bool(dropped or stopped or batch_stopped)

    def claim_media_dispatch(self, lease, purpose):
        paths = {"audio_transcription": "$.audio_transcription.cid", "vision_analysis": "$.vision_analysis.cid",
                 "exploration_vision": "$.exploration.seed"}
        path = paths.get(purpose)
        if path is None:
            return False
        # Keep the existing ledger so historical audio attempts remain fenced.
        now = self.clock()
        with self.transaction() as db:
            return db.execute("""
                INSERT OR IGNORE INTO external_audio_dispatch(task)
                SELECT id FROM external_read_task WHERE id=? AND token=? AND state='leased'
                AND lease_until>? AND expires>?
                AND json_extract(payload, ?) IS NOT NULL
            """, (lease.task_id, lease.token, now, now, path)).rowcount == 1

    def recommendation_channel(self, task_id):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            row = db.execute("SELECT json_extract(payload,'$.recommendation.channel') FROM external_read_task WHERE id=?",
                             (task_id,)).fetchone()
        return row[0] if row else None

    def authorizes_effect(self, lease):
        now = self.clock()
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            return db.execute("""
                SELECT 1 FROM external_read_task WHERE id=? AND token=? AND state='leased'
                AND lease_until>? AND expires>?
            """, (lease.task_id, lease.token, now, now)).fetchone() is not None

    def cancellation_requested(self, lease):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            return db.execute(
                "SELECT 1 FROM external_read_task WHERE id=? AND token=? AND state='cancelling'",
                (lease.task_id, lease.token),
            ).fetchone() is not None

    def latest_discovery(self, namespace):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            row = db.execute("""
                SELECT id,payload,state,result FROM external_read_task
                WHERE namespace=? AND expires>?
                  AND (json_type(payload,'$.search')='text' OR json_type(payload,'$.related')='true'
                       OR json_type(payload,'$.creator')='text' OR json_type(payload,'$.creator_from_source')='true')
                ORDER BY created DESC,rowid DESC LIMIT 1
            """, (namespace, self.clock())).fetchone()
        if row is None:
            return None
        return {"id": row[0], "seed": json.loads(row[1]), "state": row[2], "result": json.loads(row[3]) if row[3] else None}

    def status(self, namespace, task_id, *, account_current=None):
        now = self.clock()
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("""
                SELECT state,result,lease_until,payload FROM external_read_task WHERE namespace=?
                AND (id=? OR (? IS NULL AND json_type(payload,'$.exploration')='object'
                             AND json_type(payload,'$.exploration.schedule') IS NULL
                             AND json_type(payload,'$.exploration.batch_parent') IS NULL))
                AND (expires>? OR state IN ('leased','cancelling'))
                ORDER BY created DESC,rowid DESC LIMIT 1
            """, (namespace, task_id, task_id, now)).fetchone()
        if row is None:
            return None
        seed = json.loads(row["payload"])
        if account_current is not None and not account_current(seed):
            return {"state": "expired", "result": {"reason": "platform_account_changed"}}
        scope = {"purpose": "exploration"} if "exploration" in seed else {}
        if row["state"] in {"leased", "cancelling"} and row["lease_until"] <= now:
            return {**scope, "state": row["state"], "result": {"reason": "waiting_for_verified_teardown"}}
        return {**scope, "state": row["state"], "result": json.loads(row["result"]) if row["result"] else None}
