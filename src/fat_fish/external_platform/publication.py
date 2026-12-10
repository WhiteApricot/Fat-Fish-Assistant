"""Durable publication intents. Only the trusted Core may call this store."""
from contextlib import closing, contextmanager
from datetime import datetime, time as daytime, timedelta
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import time
from zoneinfo import ZoneInfo

from fat_fish.memory.experience import contains_secret


IMAGE_PUBLICATION_EXECUTION_SECONDS = 230


class UnreconciledDynamicRevision(Exception):
    """An earlier mutation of the same dynamic has an unknown outcome."""


class PublicationStore:
    def __init__(self, path, clock=time.time):
        self.path = path
        self.clock = clock
        with self._transaction() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS publication (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, version INTEGER NOT NULL,
                    body TEXT NOT NULL, digest TEXT NOT NULL, state TEXT NOT NULL,
                    approval TEXT UNIQUE, expires REAL, evidence TEXT
                );
                CREATE TABLE IF NOT EXISTS publication_version (
                    id TEXT NOT NULL, version INTEGER NOT NULL, body TEXT NOT NULL,
                    digest TEXT NOT NULL, PRIMARY KEY (id, version)
                );
                CREATE TABLE IF NOT EXISTS publication_image_asset (
                    id TEXT PRIMARY KEY, version INTEGER NOT NULL, content BLOB NOT NULL, expires REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS publication_preview (
                    id TEXT NOT NULL, version INTEGER NOT NULL, format TEXT NOT NULL,
                    sha256 TEXT NOT NULL, PRIMARY KEY (id, version, format, sha256)
                );
                CREATE TABLE IF NOT EXISTS publication_daily_policy (
                    owner TEXT PRIMARY KEY, revision INTEGER NOT NULL, timezone TEXT,
                    scopes TEXT NOT NULL, expires REAL, quota INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS publication_daily_schedule (
                    owner TEXT PRIMARY KEY, revision INTEGER NOT NULL, config TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS publication_daily_claim (
                    id TEXT PRIMARY KEY, claimed REAL NOT NULL, revision INTEGER NOT NULL, scope TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS publication_daily_recheck (
                    id TEXT PRIMARY KEY, checks INTEGER NOT NULL, ready REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS publication_submission (
                    id TEXT PRIMARY KEY, version INTEGER NOT NULL, dynamic_id TEXT NOT NULL,
                    account TEXT NOT NULL, submitted_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS publication_submission_scope (
                    id TEXT PRIMARY KEY, scope TEXT NOT NULL, claimed REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS publication_submission_scope_latest
                    ON publication_submission_scope(scope, claimed DESC);
                CREATE TABLE IF NOT EXISTS publication_manual_readback (
                    id TEXT PRIMARY KEY, room TEXT NOT NULL, sender TEXT NOT NULL,
                    checks INTEGER NOT NULL DEFAULT 0, ready REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS publication_manual_dispatch (
                    id TEXT NOT NULL, version INTEGER NOT NULL, released_at REAL NOT NULL,
                    PRIMARY KEY(id, version)
                );
                CREATE TABLE IF NOT EXISTS publication_image_dispatch (
                    id TEXT NOT NULL, version INTEGER NOT NULL, stage TEXT NOT NULL,
                    released_at REAL NOT NULL, PRIMARY KEY (id, version, stage)
                );
                CREATE TABLE IF NOT EXISTS publication_image_execution (
                    id TEXT NOT NULL, version INTEGER NOT NULL, token_hash TEXT NOT NULL,
                    expires REAL NOT NULL, PRIMARY KEY (id, version)
                );
                CREATE TABLE IF NOT EXISTS publication_image_submission (
                    id TEXT PRIMARY KEY, version INTEGER NOT NULL, remote_image TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS publication_delete_acceptance (
                    id TEXT NOT NULL, version INTEGER NOT NULL, http_status INTEGER NOT NULL,
                    PRIMARY KEY (id, version)
                );
                CREATE TABLE IF NOT EXISTS publication_experience (
                    id TEXT PRIMARY KEY, ready REAL NOT NULL, expires REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS publication_autonomous_comment (
                    id TEXT PRIMARY KEY, account TEXT NOT NULL, target TEXT NOT NULL,
                    revision INTEGER NOT NULL, reserved REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS publication_top_level_comment (
                    account TEXT NOT NULL, comment_type INTEGER NOT NULL, oid TEXT NOT NULL,
                    target TEXT NOT NULL, route TEXT NOT NULL, operation TEXT NOT NULL,
                    PRIMARY KEY(account, comment_type, oid), UNIQUE(account, target)
                );
                CREATE TABLE IF NOT EXISTS publication_top_level_epoch (
                    id INTEGER PRIMARY KEY CHECK(id=1), started REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS publication_autonomous_reply (
                    id TEXT PRIMARY KEY, account TEXT NOT NULL, actor_hash TEXT NOT NULL,
                    target TEXT NOT NULL, root TEXT NOT NULL, revision INTEGER NOT NULL, reserved REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS publication_autonomous_reply_window
                    ON publication_autonomous_reply(account, reserved);
                -- Historical table name, shared by explicitly authorized video interactions.
                CREATE TABLE IF NOT EXISTS publication_favorite (
                    id TEXT PRIMARY KEY, account TEXT NOT NULL, target TEXT NOT NULL, claimed REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS publication_favorite_window ON publication_favorite(account, claimed);
                CREATE TABLE IF NOT EXISTS publication_approval_event (
                    event TEXT PRIMARY KEY
                );
            """)
            db.execute("INSERT OR IGNORE INTO publication_top_level_epoch VALUES (1, ?)", (self.clock(),))

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def _encode_payload(owner, operation, payload):
        if not owner or not operation or not isinstance(payload, dict) or contains_secret(payload):
            raise ValueError("Invalid publication")
        body = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False, ensure_ascii=False)
        if len(body.encode()) > 65536:
            raise ValueError("Publication exceeds payload budget")
        return body, hashlib.sha256(body.encode()).hexdigest()

    def save(self, owner, operation, payload, *, previous_version, image=None):
        if isinstance(payload, dict) and (
                payload.get("kind") == "bilibili_dynamic_image" or "original_image" in payload
                or "original_images" in payload):
            from fat_fish.external_platform.image_publication import image_description, image_group_description

            if payload.get("kind") == "bilibili_dynamic_image":
                assets = image_group_description(image)
                expected = bool(assets) and payload.get("media") == assets
            elif "original_images" in payload:
                assets = image_group_description(image)
                expected = (len(assets) >= 2 and payload.get("preview_assets") == assets
                            and payload.get("kind") in {"bilibili_dynamic_edit", "bilibili_dynamic_delete"})
            else:
                asset = image_description(image)
                expected = (asset is not None and payload.get("kind") in {"bilibili_dynamic_edit", "bilibili_dynamic_delete"}
                            and payload.get("preview_asset") == asset)
            if not expected:
                raise ValueError("Publication image does not match the version")
        elif image is not None:
            raise ValueError("Unexpected publication image")
        body, digest = self._encode_payload(owner, operation, payload)
        with self._transaction() as db:
            if previous_version == 0:
                db.execute("INSERT INTO publication VALUES (?, ?, 1, ?, ?, 'draft', NULL, NULL, NULL)",
                           (operation, owner, body, digest))
            elif not db.execute("""
                UPDATE publication SET version=version+1, body=?, digest=?, state='draft',
                    approval=NULL, expires=NULL
                WHERE id=? AND owner=? AND version=? AND state IN ('draft','previewed','approved')
            """, (body, digest, operation, owner, previous_version)).rowcount:
                raise ValueError("Publication is no longer editable at that version")
            db.execute("INSERT INTO publication_version VALUES (?, ?, ?, ?)",
                       (operation, previous_version + 1, body, digest))
            if image is not None:
                db.execute("PRAGMA secure_delete=ON")
                now = self.clock()
                db.execute("DELETE FROM publication_image_asset WHERE id=? OR expires<=?", (operation, now))
                used = db.execute("SELECT coalesce(sum(length(content)), 0) FROM publication_image_asset").fetchone()[0]
                if used + len(image) > 16 * 1024 * 1024:
                    raise ValueError("Publication image storage budget exhausted")
                db.execute("INSERT INTO publication_image_asset VALUES (?, ?, ?, ?)",
                           (operation, previous_version + 1, image, now + 86400))
        return previous_version + 1, digest


    def draft(self, owner, operation):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("""
                SELECT version, digest, body FROM publication
                WHERE id=? AND owner=? AND state IN ('draft','previewed','approved')
            """, (operation, owner)).fetchone()
        if row is None:
            return None
        return {"version": row["version"], "digest": row["digest"], "payload": json.loads(row["body"])}

    def operation_kind(self, owner, operation):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            row = db.execute("SELECT json_extract(body, '$.kind') FROM publication WHERE id=? AND owner=?",
                             (operation, owner)).fetchone()
            return row[0] if row else None

    def image_asset(self, owner, operation, version, digest):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            row = db.execute("""
                SELECT content FROM publication JOIN publication_image_asset USING(id, version)
                WHERE publication.id=? AND owner=? AND version=? AND digest=? AND publication_image_asset.expires>?
            """,
                            (operation, owner, version, digest, self.clock())).fetchone()
            return row[0] if row else None

    def expire_image_assets(self):
        with self._transaction() as db:
            db.execute("PRAGMA secure_delete=ON")
            db.execute("DELETE FROM publication_image_asset WHERE expires<=?", (self.clock(),))

    def previewed(self, owner, operation, version, digest, *, artifact=None, refresh=False):
        if artifact is not None:
            format, sha256 = artifact
            if format not in {"pdf", "word", "text"} or not re.fullmatch(r"[a-f0-9]{64}", sha256):
                raise ValueError("Invalid publication preview receipt")
        with self._transaction() as db:
            if not db.execute("""
                UPDATE publication SET state='previewed'
                WHERE id=? AND owner=? AND version=? AND digest=?
                  AND (state='draft' OR (? AND state='previewed'))
                  AND ((json_extract(body, '$.kind') IS NOT 'bilibili_dynamic_image'
                        AND json_type(body, '$.original_image') IS NULL
                        AND json_type(body, '$.original_images') IS NULL)
                       OR (? AND EXISTS (SELECT 1 FROM publication_image_asset AS asset
                                         WHERE asset.id=publication.id AND asset.version=publication.version
                                           AND asset.expires>?)))
                        """, (operation, owner, version, digest, refresh, artifact is not None, self.clock())).rowcount:
                return False
            if artifact is not None:
                db.execute("INSERT OR IGNORE INTO publication_preview VALUES (?, ?, ?, ?)",
                           (operation, version, format, sha256))
            return True

    def approve(self, owner, operation, version, digest, event, *, expires):
        if not event or not self.clock() < expires <= self.clock() + 300:
            raise ValueError("Invalid publication approval lifetime")
        with self._transaction() as db:
            if not db.execute("""
                UPDATE publication SET state='approved', approval=?, expires=?
                WHERE id=? AND owner=? AND version=? AND digest=? AND state='previewed'
                  AND ((json_extract(body, '$.kind') IS NOT 'bilibili_dynamic_image'
                        AND json_type(body, '$.original_image') IS NULL
                        AND json_type(body, '$.original_images') IS NULL)
                       OR EXISTS (SELECT 1 FROM publication_image_asset AS asset
                                 WHERE asset.id=publication.id AND asset.version=publication.version AND asset.expires>?))
            """, (event, expires, operation, owner, version, digest, self.clock())).rowcount:
                return False
            db.execute("INSERT INTO publication_approval_event VALUES (?)", (event,))
            return True

    def claim(self, owner, operation, version, digest, *, authorize, receipt_scope=None, receipt_origin=None,
              image_execution=None):
        """Reserve one dispatch. An interrupted dispatch remains reconcilable."""
        with self._transaction() as db:
            if not authorize():
                raise PermissionError("Publication authorization revoked")
            now = self.clock()
            row = db.execute("""
                UPDATE publication SET state=CASE WHEN EXISTS (
                    SELECT 1 FROM publication AS pending
                    WHERE pending.state='unknown' AND pending.id!=publication.id
                      AND json_extract(publication.body, '$.kind') IN ('bilibili_dynamic_edit','bilibili_dynamic_delete')
                      AND json_extract(pending.body, '$.kind') IN ('bilibili_dynamic_edit','bilibili_dynamic_delete')
                      AND json_extract(pending.body, '$.account')=json_extract(publication.body, '$.account')
                      AND json_extract(pending.body, '$.target')=json_extract(publication.body, '$.target')
                ) THEN 'approved' ELSE 'unknown' END
                WHERE id=? AND owner=? AND version=? AND digest=? AND state='approved' AND expires>?
                AND (? IS NULL OR json_extract(body, '$.kind')='bilibili_dynamic_image')
                AND ((json_extract(body, '$.kind') IS NOT 'bilibili_dynamic_image'
                        AND json_type(body, '$.original_image') IS NULL
                        AND json_type(body, '$.original_images') IS NULL)
                     OR EXISTS (SELECT 1 FROM publication_image_asset AS asset WHERE asset.id=publication.id
                               AND asset.version=publication.version AND asset.expires>?))
                AND NOT EXISTS (
                    SELECT 1 FROM publication AS pending
                    WHERE pending.state='unknown' AND pending.id!=publication.id
                      AND json_extract(publication.body, '$.kind')='bilibili_comment'
                      AND json_extract(pending.body, '$.kind')='bilibili_comment'
                      AND json_extract(publication.body, '$.account')=json_extract(pending.body, '$.account')
                      AND json_extract(pending.body, '$.target')=json_extract(publication.body, '$.target')
                      AND json_extract(publication.body, '$.parent') IS json_extract(pending.body, '$.parent')
                      AND json_extract(publication.body, '$.body')=json_extract(pending.body, '$.body')
                )
                RETURNING body, state
            """, (operation, owner, version, digest, now, image_execution, now)).fetchone()
            if row is None:
                return None
            if row["state"] == "approved":
                raise UnreconciledDynamicRevision
            if image_execution is not None:
                # A restarted dispatcher can inspect receipts but cannot resume physical writes.
                token_hash = hashlib.sha256(image_execution.encode()).hexdigest()
                db.execute("INSERT INTO publication_image_execution VALUES (?,?,?,?)",
                           (operation, version, token_hash, now + IMAGE_PUBLICATION_EXECUTION_SECONDS))
            if receipt_scope is not None:
                db.execute("INSERT INTO publication_submission_scope VALUES (?,?,?)",
                           (operation, receipt_scope, now))
                if receipt_origin is not None:
                    room, sender = receipt_origin
                    db.execute("INSERT INTO publication_manual_readback(id,room,sender,ready) VALUES (?,?,?,?)",
                               (operation, room, sender, now + 30))
            return json.loads(row["body"])

    def release_manual_submission(self, owner, operation, version, digest, *, account):
        """Record that the verified publisher is about to receive the one-time POST grant."""
        with self._transaction() as db:
            return db.execute("""
                INSERT INTO publication_manual_dispatch
                SELECT id, version, ? FROM publication
                WHERE id=? AND owner=? AND version=? AND digest=? AND state='unknown'
                  AND coalesce(json_extract(body,'$.account'), ?)=?
                ON CONFLICT(id,version) DO NOTHING
            """, (self.clock(), operation, owner, version, digest, account, account)).rowcount == 1

    def manual_submission_released(self, owner, operation, version, digest):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            return db.execute("""
                SELECT 1 FROM publication JOIN publication_manual_dispatch USING(id, version)
                WHERE id=? AND owner=? AND version=? AND digest=?
            """, (operation, owner, version, digest)).fetchone() is not None

    def recoverable_manual_readbacks(self, account):
        now = self.clock()
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            return db.execute("""
                SELECT p.id,p.owner,p.version,p.digest,coalesce(json_extract(p.body,'$.kind'),'bilibili_dynamic_text'),
                       route.room,route.sender,submission.dynamic_id,scope.scope
                FROM publication p JOIN publication_manual_readback route USING(id)
                JOIN publication_submission_scope scope USING(id)
                JOIN publication_submission submission USING(id,version)
                WHERE p.state='unknown' AND route.checks<3 AND route.ready<=?
                  AND submission.account=? AND submission.submitted_at>?
                  AND json_extract(p.body,'$.account')=submission.account
                  AND coalesce(json_extract(p.body,'$.kind'),'bilibili_dynamic_text')
                        IN ('bilibili_dynamic_text','bilibili_dynamic_image','bilibili_dynamic_edit','bilibili_dynamic_delete')
                ORDER BY route.ready,p.id LIMIT 16
            """, (now, account, now - 1800)).fetchall()

    def reserve_manual_recheck(self, operation):
        now = self.clock()
        with self._transaction() as db:
            return db.execute("""
                UPDATE publication_manual_readback SET checks=checks+1,ready=?+90*(checks+1)
                WHERE id=? AND checks<3 AND ready<=? AND EXISTS(
                    SELECT 1 FROM publication WHERE id=? AND state='unknown'
                )
            """, (now, operation, now, operation)).rowcount == 1

    def scoped_submission(self, owner, scope, account):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            return db.execute("""
                SELECT p.id, p.version, p.digest
                FROM publication_submission_scope s JOIN publication p USING(id)
                WHERE s.scope=? AND p.owner=? AND json_extract(p.body, '$.account')=?
                  AND p.state IN ('unknown','succeeded','failed','not_submitted')
                ORDER BY (p.state='unknown') DESC, s.claimed DESC, s.rowid DESC LIMIT 1
            """, (scope, owner, account)).fetchone()

    def submission_scope_matches(self, owner, operation, scope):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            return db.execute("""
                SELECT 1 FROM publication p LEFT JOIN publication_submission_scope s USING(id)
                WHERE p.id=? AND p.owner=? AND (s.id IS NULL OR s.scope=?)
            """, (operation, owner, scope)).fetchone() is not None

    def claim_video_interaction(self, owner, operation, payload, *, authorize):
        kind = payload.get("kind")
        if kind not in {"bilibili_favorite", "bilibili_video_like", "bilibili_dynamic_like"}:
            raise ValueError("Expected video interaction")
        body, digest = self._encode_payload(owner, operation, payload)
        account, target = payload["account"], payload["target"]
        with self._transaction() as db:
            if not authorize():
                return None
            now = self.clock()
            quota = db.execute("""
                SELECT count(CASE WHEN c.claimed>? THEN 1 END),
                    max(p.state='unknown' OR (c.target=? AND c.claimed>?))
                FROM publication_favorite c JOIN publication p USING(id)
                WHERE c.account=? AND json_extract(p.body,'$.kind')=? AND p.state!='not_submitted'
            """, (now - 86_400, target, now - 30 * 86_400, account, kind)).fetchone()
            if quota[0] >= 3 or quota[1]:
                return None
            if not db.execute("""
                INSERT OR IGNORE INTO publication VALUES (?, ?, 1, ?, ?, 'unknown', NULL, NULL, NULL)
            """, (operation, owner, body, digest)).rowcount:
                return None
            db.execute("INSERT INTO publication_version VALUES (?, 1, ?, ?)", (operation, body, digest))
            db.execute("INSERT INTO publication_favorite VALUES (?, ?, ?, ?)", (operation, account, target, now))
        return 1, digest

    def unresolved_video_interaction(self, owner, account, kind, folder):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            return db.execute("""
                SELECT p.id,p.version,p.digest FROM publication p JOIN publication_favorite c USING(id)
                WHERE p.owner=? AND c.account=? AND p.state='unknown'
                  AND json_extract(p.body,'$.kind')=? AND json_extract(p.body,'$.folder') IS ?
                LIMIT 1
            """, (owner, account, kind, folder)).fetchone()

    def oldest_unresolved_favorite(self, owner, account):
        """Locate receipts scoped to the current Bot, including previously configured folders."""
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            return db.execute("""
                SELECT p.id, p.version, p.digest FROM publication p JOIN publication_favorite c USING(id)
                WHERE p.owner=? AND c.account=? AND p.state='unknown'
                  AND json_extract(p.body,'$.kind')='bilibili_favorite'
                ORDER BY c.claimed, p.id LIMIT 1
            """, (owner, account)).fetchone()

    def close_abandoned_video_interaction(self, owner, operation, version, digest, *, kind, account, folder, authorize):
        with self._transaction() as db:
            if not authorize():
                return False
            return db.execute("""
                UPDATE publication SET state='not_submitted', evidence='preflight'
                WHERE owner=? AND id=? AND version=? AND digest=? AND state='unknown'
                  AND json_extract(body,'$.kind')=? AND json_extract(body,'$.folder') IS ?
                  AND EXISTS(SELECT 1 FROM publication_favorite c
                             WHERE c.id=publication.id AND c.account=? AND c.claimed<=?)
                  AND NOT EXISTS(SELECT 1 FROM publication_submission s WHERE s.id=publication.id)
            """, (owner, operation, version, digest, kind, folder, account, self.clock() - 60)).rowcount == 1

    def claim_autonomous_comment(self, owner, operation, payload, *, revision, authorize, reply_actor=None, card_effect=False, stranger_limit=3):
        """Reserve one authorized public comment or reply atomically with its rolling quota."""
        root, parent = payload.get("root"), payload.get("parent")
        if (type(revision) is not int or revision < 1 or payload.get("kind") != "bilibili_comment"
                or (reply_actor is None and (root is not None or parent is not None))
                or (reply_actor is not None and (not root or not parent or not re.fullmatch(r"[0-9a-f]{64}", reply_actor)))):
            raise ValueError("Invalid autonomous comment policy claim")
        body, digest = self._encode_payload(owner, operation, payload)
        account, target = payload["account"], payload["target"]
        with self._transaction() as db:
            if not authorize() or self._unknown_comments(db, account):
                return None
            now = self.clock()
            if card_effect and reply_actor is None:
                count = db.execute("""
                    SELECT count(*) FROM publication_autonomous_comment c JOIN publication p USING(id)
                    WHERE c.account=? AND c.reserved>? AND p.state!='not_submitted'
                """, (account, now - 86_400)).fetchone()[0]
                if count >= 12:
                    return None
            elif reply_actor is not None:
                if stranger_limit is not None:
                    from fat_fish.external_platform.interaction_settings import valid_reply_quota

                    if not valid_reply_quota(stranger_limit):
                        raise ValueError("Invalid actor reply quota")
                    count = db.execute("""SELECT count(*) FROM publication_autonomous_reply c
                        JOIN publication p USING(id) WHERE c.account=? AND c.actor_hash=?
                        AND c.reserved>? AND p.state!='not_submitted'""",
                        (account, reply_actor, now - 7 * 86_400)).fetchone()[0]
                    if count >= stranger_limit:
                        return None
            elif db.execute("""
                SELECT 1 FROM publication_autonomous_comment c JOIN publication p USING(id)
                WHERE c.account=? AND p.state!='not_submitted'
                AND (c.reserved>? OR (c.target=? AND c.reserved>?))
                LIMIT 1
            """, (account, now - 86_400, target, now - 30 * 86_400)).fetchone():
                return None
            if not db.execute("""
                INSERT OR IGNORE INTO publication VALUES (?, ?, 1, ?, ?, 'unknown', NULL, NULL, NULL)
            """, (operation, owner, body, digest)).rowcount:
                return None
            db.execute("INSERT INTO publication_version VALUES (?, 1, ?, ?)", (operation, body, digest))
            if reply_actor is None:
                db.execute("INSERT INTO publication_autonomous_comment VALUES (?, ?, ?, ?, ?)",
                           (operation, account, target, revision, now))
            else:
                db.execute("INSERT INTO publication_autonomous_reply VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (operation, account, reply_actor, target, root, revision, now))
        return 1, digest

    @staticmethod
    def _unknown_comments(db, account, excluding=None):
        return db.execute("""
            SELECT 1 FROM publication
            WHERE state='unknown' AND json_extract(body, '$.kind')='bilibili_comment'
              AND json_extract(body, '$.account')=? AND (? IS NULL OR id!=?)
            LIMIT 1
        """, (account, excluding, excluding)).fetchone() is not None

    def has_unresolved_comments(self, account, *, excluding=None):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            return self._unknown_comments(db, account, excluding)

    def claim_automatic_top_level(self, account, intent, route, operation, *, shares=None):
        """Fence both automatic top-level routes immediately before sending to Bilibili."""
        from fat_fish.external_platform.bili_comment_post import CommentIntent

        if (not isinstance(intent, CommentIntent) or intent.root is not None or intent.parent is not None
                or not CommentIntent._id(account) or route not in {"review", "scheduled_mention"}
                or not isinstance(operation, str) or not operation):
            raise ValueError("Invalid automatic top-level comment")
        shares = Path(shares) if shares is not None else Path(self.path).with_name("ffa-external-reads.db")
        with self._transaction() as db:
            epoch = db.execute("SELECT started FROM publication_top_level_epoch WHERE id=1").fetchone()[0]
            prior_review = db.execute("""
                SELECT c.id FROM publication_autonomous_comment c JOIN publication p USING(id)
                WHERE c.account=? AND c.reserved<? AND p.state IN ('unknown','succeeded')
                  AND (c.target=? OR (json_extract(p.body,'$.comment_type')=? AND json_extract(p.body,'$.oid')=?))
                LIMIT 1
            """, (account, epoch, intent.target, intent.comment_type, intent.oid)).fetchone()
            prior_mention = (self._legacy_scheduled_mention(shares, account, intent, epoch)
                             if prior_review is None and shares.exists() else None)
            if prior_review is not None:
                route, operation = "review", prior_review[0]
            elif prior_mention is not None:
                route, operation = "scheduled_mention", prior_mention
            created = db.execute("INSERT OR IGNORE INTO publication_top_level_comment VALUES (?, ?, ?, ?, ?, ?)",
                                 (account, intent.comment_type, intent.oid, intent.target, route, operation)).rowcount
            return created == 1 and prior_review is None and prior_mention is None

    @staticmethod
    def _legacy_scheduled_mention(shares, account, intent, epoch):
        # Old shares identify scheduled deliveries through the saved offer. The epoch excludes new
        # lane claims, so opposite lanes cannot both fail by seeing the other's staging row.
        with closing(sqlite3.connect(shares.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='external_share_operation'").fetchone():
                return None
            row = db.execute("""
                SELECT s.token FROM external_share_operation s JOIN external_share_offer o USING(token)
                WHERE s.channel='bilibili_mention' AND s.state IN ('unknown','submitted') AND s.created<?
                  AND json_extract(o.evidence,'$.scheduled_channel')='bilibili_mention'
                  AND json_extract(s.mention_intent,'$.account')=?
                  AND (json_extract(s.mention_intent,'$.target')=? OR (
                       json_extract(s.mention_intent,'$.comment_type')=? AND json_extract(s.mention_intent,'$.oid')=?))
                LIMIT 1
            """, (epoch, account, intent.target, intent.comment_type, intent.oid)).fetchone()
            return row[0] if row is not None else None

    def operation_state(self, owner, operation, version, digest, *, require_live_manual=False):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            row = db.execute("""
                SELECT state, expires FROM publication
                WHERE id=? AND owner=? AND version=? AND digest=?
            """, (operation, owner, version, digest)).fetchone()
        if row is None:
            return None
        state, expires = row
        if require_live_manual and (state != "unknown" or expires is None or expires <= self.clock()):
            return None
        return state

    def release_image_stage(self, owner, operation, version, digest, stage, *, execution, repeat_upload=False):
        if stage not in {"upload", "create"} or (repeat_upload and stage != "upload"):
            raise ValueError("Invalid image publication stage")
        token_hash = hashlib.sha256(execution.encode()).hexdigest()
        with self._transaction() as db:
            now = self.clock()
            result = db.execute("""
                INSERT INTO publication_image_dispatch
                SELECT p.id, p.version, ?, ? FROM publication p
                JOIN publication_image_execution e ON e.id=p.id AND e.version=p.version
                JOIN publication_image_asset a ON a.id=p.id AND a.version=p.version
                WHERE p.id=? AND p.owner=? AND p.version=? AND p.digest=? AND p.state='unknown'
                  AND e.token_hash=? AND e.expires>? AND a.expires>?
                  AND NOT EXISTS (SELECT 1 FROM publication_image_dispatch s
                                  WHERE s.id=p.id AND s.version=p.version AND s.stage='create')
                  AND (?='upload' OR EXISTS (SELECT 1 FROM publication_image_dispatch s
                                             WHERE s.id=p.id AND s.version=p.version AND s.stage='upload'))
                ON CONFLICT(id, version, stage) DO UPDATE SET released_at=publication_image_dispatch.released_at
                WHERE ?
            """, (stage, now, operation, owner, version, digest, token_hash, now, now, stage, repeat_upload))
            return now if result.rowcount == 1 else None

    def image_dispatch_stages(self, owner, operation, version, digest):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            rows = db.execute("""
                SELECT s.stage FROM publication_image_dispatch s JOIN publication p USING(id, version)
                WHERE p.id=? AND p.owner=? AND p.version=? AND p.digest=?
                ORDER BY CASE s.stage WHEN 'upload' THEN 0 ELSE 1 END
            """, (operation, owner, version, digest)).fetchall()
        return tuple(row[0] for row in rows)

    def remember_submission(self, owner, operation, version, digest, *, native_id, account, submitted_at, remote_image=None):
        # The historical dynamic_id column stores native IDs for both operations.
        with self._transaction() as db:
            saved = db.execute("""
                INSERT INTO publication_submission
                SELECT id, version, ?, ?, ? FROM publication
                WHERE id=? AND owner=? AND version=? AND digest=? AND state='unknown'
                ON CONFLICT(id) DO NOTHING
            """, (native_id, account, submitted_at, operation, owner, version, digest)).rowcount == 1
            if saved and remote_image is not None:
                db.execute("INSERT INTO publication_image_submission VALUES (?, ?, ?)",
                           (operation, version, remote_image))
            return saved

    def pending_image_submission(self, owner, operation, version, digest):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            row = db.execute("""
                SELECT remote_image FROM publication
                JOIN publication_image_submission USING(id, version)
                WHERE publication.id=? AND owner=? AND version=? AND digest=? AND state='unknown'
            """, (operation, owner, version, digest)).fetchone()
            return row[0] if row else None

    def remember_delete_acceptance(self, owner, operation, version, digest, *, account, http_status, code):
        if type(http_status) is not int or not 200 <= http_status < 300 or type(code) is not int or code != 0:
            return False
        with self._transaction() as db:
            return db.execute("""
                INSERT INTO publication_delete_acceptance
                SELECT p.id, p.version, ? FROM publication p JOIN publication_submission s USING(id, version)
                WHERE p.id=? AND p.owner=? AND p.version=? AND p.digest=? AND p.state='unknown'
                  AND json_extract(p.body, '$.kind')='bilibili_dynamic_delete'
                  AND s.account=? AND s.account=json_extract(p.body, '$.account')
                  AND s.dynamic_id=json_extract(p.body, '$.target')
                ON CONFLICT(id, version) DO NOTHING
            """, (http_status, operation, owner, version, digest, account)).rowcount == 1

    def delete_accepted(self, owner, operation, version, digest, *, account):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            return bool(db.execute("""
                SELECT 1 FROM publication p JOIN publication_delete_acceptance a USING(id, version)
                JOIN publication_submission s USING(id, version)
                WHERE p.id=? AND p.owner=? AND p.version=? AND p.digest=? AND s.account=?
            """, (operation, owner, version, digest, account)).fetchone())

    def pending_submission(self, owner, operation, version, digest):
        return self._submission(owner, operation, version, digest, "unknown")

    def verified_submission(self, owner, operation, version, digest):
        return self._submission(owner, operation, version, digest, "succeeded")

    def _submission(self, owner, operation, version, digest, state):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("""
                SELECT body, dynamic_id, account, submitted_at
                FROM publication JOIN publication_submission USING(id, version)
                WHERE publication.id=? AND owner=? AND version=? AND digest=? AND state=?
            """, (operation, owner, version, digest, state)).fetchone()
        if row is None:
            return None
        return json.loads(row["body"]), row["dynamic_id"], row["account"], row["submitted_at"]

    def record_not_submitted(self, owner, operation, version, digest, reason):
        if reason not in {"invalid_text", "profile_of_tool", "preflight", "revoked"}:
            raise ValueError("Unrecognized preflight reason")
        with self._transaction() as db:
            return db.execute("""
                UPDATE publication SET state='not_submitted', evidence=?
                WHERE id=? AND owner=? AND version=? AND digest=? AND state='unknown'
                  AND NOT EXISTS (SELECT 1 FROM publication_submission WHERE id=publication.id)
                  AND NOT EXISTS (SELECT 1 FROM publication_manual_dispatch WHERE id=publication.id
                                  AND version=publication.version)
            """, (reason, operation, owner, version, digest)).rowcount == 1

    def settle(self, owner, operation, version, digest, *, succeeded, evidence):
        """Core must verify the platform evidence independently before settling."""
        if type(succeeded) is not bool or not isinstance(evidence, str) or not evidence or contains_secret(evidence):
            raise ValueError("Verified evidence required")
        state = "succeeded" if succeeded else "failed"
        with self._transaction() as db:
            row = db.execute("""
                UPDATE publication SET state=?, evidence=?
                WHERE id=? AND owner=? AND version=? AND digest=? AND state='unknown'
                RETURNING body
            """, (state, evidence, operation, owner, version, digest)).fetchone()
            if row is None:
                return False
            payload = json.loads(row["body"])
            if succeeded and payload.get("kind") == "bilibili_comment" and payload.get("experience_origin"):
                now = self.clock()
                db.execute("""
                    INSERT INTO publication_experience
                    SELECT id, ?, ? FROM publication_submission WHERE id=? AND version=?
                """, (now, now + 86400, operation, version))
            return True


    def due_experiences(self):
        now = self.clock()
        with self._transaction() as db:
            db.execute("DELETE FROM publication_experience WHERE expires<=?", (now,))
            rows = db.execute("""
                SELECT p.id, p.owner, json_extract(p.body, '$.target') AS target,
                    json_extract(p.body, '$.experience_origin') AS origin,
                    json_type(p.body, '$.root') = 'text' AS reply,
                    s.dynamic_id, s.account, s.submitted_at
                FROM publication_experience x JOIN publication p USING(id)
                JOIN publication_submission s USING(id, version)
                WHERE x.ready<=? AND p.state='succeeded'
                ORDER BY x.ready, x.id LIMIT 4
            """, (now,)).fetchall()
        return [(row["id"], row["owner"], row["target"], row["origin"], row["dynamic_id"],
                 row["account"], row["submitted_at"], bool(row["reply"])) for row in rows]

    def finish_experience(self, operation, *, retry=False):
        with self._transaction() as db:
            if retry:
                db.execute("UPDATE publication_experience SET ready=? WHERE id=?", (self.clock() + 60, operation))
            else:
                db.execute("DELETE FROM publication_experience WHERE id=?", (operation,))

    def daily_policy(self, owner):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("""
                SELECT publication_daily_policy.*, config FROM publication_daily_policy
                LEFT JOIN publication_daily_schedule USING(owner, revision) WHERE owner=?
            """, (owner,)).fetchone()
        if row is None:
            return None
        return {"revision": row["revision"], "timezone": row["timezone"],
                "expires": row["expires"], "quota": row["quota"], "scopes": json.loads(row["scopes"]),
                "enabled": row["timezone"] is not None and row["expires"] > self.clock(),
                "schedule": json.loads(row["config"]) if row["config"] else None}

    def configure_daily(self, owner, *, authorize_owner, scopes=(), timezone=None, expires=None, quota=1, schedule=None):
        """An absent timezone disables the grant and invalidates queued revisions."""
        if not owner or not authorize_owner():
            raise PermissionError("Daily publication policy requires owner authorization")
        if timezone is None:
            if scopes or expires is not None or schedule is not None:
                raise ValueError("Disabled policies cannot carry a grant")
        else:
            ZoneInfo(timezone)
            if (not scopes or any(not isinstance(scope, str) or not scope for scope in scopes)
                    or not isinstance(expires, (int, float)) or not math.isfinite(expires)
                    or expires <= self.clock() or type(quota) is not int or quota < 1):
                raise ValueError("Invalid daily publication grant")
        config = json.dumps(schedule, sort_keys=True, allow_nan=False) if schedule is not None else None
        with self._transaction() as db:
            if not authorize_owner():
                raise PermissionError("Daily publication authorization changed")
            revision = db.execute("""
                INSERT INTO publication_daily_policy VALUES (?, 1, ?, ?, ?, ?)
                ON CONFLICT(owner) DO UPDATE SET revision=revision+1, timezone=excluded.timezone,
                    scopes=excluded.scopes, expires=excluded.expires, quota=excluded.quota
                RETURNING revision
            """, (owner, timezone, json.dumps(sorted(set(scopes))), expires, quota)).fetchone()[0]
            db.execute("DELETE FROM publication_daily_schedule WHERE owner=?", (owner,))
            if config is not None:
                db.execute("INSERT INTO publication_daily_schedule VALUES (?, ?, ?)", (owner, revision, config))
        return revision

    def daily_attempts(self, owner, prefix):
        """Read only the immutable candidate versions allocated to this day."""
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            rows = db.execute("""
                SELECT p.id,p.version,p.digest,p.body,p.state,s.submitted_at FROM publication p
                JOIN publication_daily_claim USING(id)
                LEFT JOIN publication_submission s ON s.id=p.id AND s.version=p.version
                WHERE p.owner=? AND p.id LIKE ? ORDER BY claimed,p.id
            """, (owner, prefix + "%")).fetchall()
            return tuple({"id": ident, "version": version, "digest": digest, "payload": json.loads(body),
                          "state": state, "submitted_at": submitted_at}
                         for ident, version, digest, body, state, submitted_at in rows)

    def unresolved_daily(self, owner, account):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            row = db.execute("""
                SELECT publication.id, publication.version, digest, submission.dynamic_id
                FROM publication JOIN publication_daily_claim USING(id)
                LEFT JOIN publication_submission AS submission USING(id, version)
                WHERE owner=? AND publication.state='unknown' AND json_extract(body,'$.account')=?
                ORDER BY claimed,id LIMIT 1
            """, (owner, account)).fetchone()
        return dict(zip(("id", "version", "digest", "receipt"), row)) if row else None

    def daily_frozen_on_other_account(self, owner, account):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            return db.execute("""
                SELECT 1 FROM publication JOIN publication_daily_claim USING(id)
                WHERE owner=? AND state='unknown' AND json_extract(body,'$.account') IS NOT ?
                LIMIT 1
            """, (owner, account)).fetchone() is not None

    def reserve_daily_recheck(self, operation):
        now = self.clock()
        with self._transaction() as db:
            if not db.execute("""
                SELECT 1 FROM publication JOIN publication_daily_claim USING(id)
                JOIN publication_submission USING(id,version)
                WHERE publication.id=? AND state='unknown'
            """, (operation,)).fetchone():
                return None
            row = db.execute("SELECT checks, ready FROM publication_daily_recheck WHERE id=?", (operation,)).fetchone()
            checks = row["checks"] if row else 0
            if checks >= 3:
                return None
            if row and row["ready"] > now:
                return False
            db.execute("""
                INSERT INTO publication_daily_recheck VALUES (?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET checks=excluded.checks, ready=excluded.ready
            """, (operation, checks + 1, now + 90 * (checks + 1)))
            return checks + 1

    def claim_daily(self, owner, operation, payload, *, revision, scope, verify):
        """Authorize current evidence and reserve an autonomous dispatch in one transaction.

        The trusted verifier checks the reviewed payload, current account state,
        provenance, scope and local-day evidence. A false result leaves no claim.
        """
        body, digest = self._encode_payload(owner, operation, payload)
        with self._transaction() as db:
            now = self.clock()
            policy = db.execute("""
                SELECT * FROM publication_daily_policy
                WHERE owner=? AND revision=? AND timezone IS NOT NULL AND expires>?
            """, (owner, revision, now)).fetchone()
            if policy is None or scope not in json.loads(policy["scopes"]):
                return None
            zone = ZoneInfo(policy["timezone"])
            local = datetime.fromtimestamp(now, zone)
            start = datetime.combine(local.date(), daytime.min, zone).timestamp()
            end = datetime.combine(local.date() + timedelta(days=1), daytime.min, zone).timestamp()
            if db.execute("""
                SELECT 1 FROM publication_daily_claim JOIN publication USING (id)
                WHERE publication.owner=? AND publication.state='unknown'
            """, (owner,)).fetchone():
                return None
            used = db.execute("""
                SELECT count(*) FROM publication_daily_claim JOIN publication USING (id)
                WHERE publication.owner=? AND publication.state!='not_submitted' AND claimed>=? AND claimed<?
            """, (owner, start, end)).fetchone()[0]
            if used >= policy["quota"] or not verify(json.loads(body), scope, local.date(), zone):
                return None
            if not db.execute("""
                INSERT INTO publication VALUES (?, ?, 1, ?, ?, 'unknown', NULL, NULL, NULL)
                ON CONFLICT(id) DO NOTHING
            """, (operation, owner, body, digest)).rowcount:
                return None
            db.execute("INSERT INTO publication_version VALUES (?, 1, ?, ?)", (operation, body, digest))
            db.execute("INSERT INTO publication_daily_claim VALUES (?, ?, ?, ?)",
                       (operation, now, revision, scope))
            return 1, digest
