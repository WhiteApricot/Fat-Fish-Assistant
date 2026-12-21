"""Suspend old external authorizations in a detached restore before it can run."""

from contextlib import closing
from hashlib import sha256
import json
import re
import sqlite3


def external_scratch(relative):
    parts = relative.casefold().split("/")
    return (len(parts) > 1 and parts[0] == "private" and
            (parts[1].startswith("ffa-dsh-") or parts[1] in {"ffa-public-audio", "ffa-public-vision", "xhs"}))


def portable_paths(root):
    """Do not even traverse account sessions, temporary uploads or optional interpreters."""
    if root.name != "private":
        yield from root.rglob("*")
        return
    for path in root.glob("*"):
        if path.name.casefold() == "xhs":
            continue
        yield path
        if not path.is_symlink() and not path.is_junction() and path.is_dir():
            yield from path.rglob("*")


def _actions(private):
    """Only export minimal receipts. Never copy the account's working database."""
    base = private / "xhs"
    if not base.is_dir() or base.is_symlink() or base.is_junction():
        return
    for account in base.iterdir():
        if (not re.fullmatch("[a-f0-9]{24}", account.name)
                or account.is_symlink() or account.is_junction()):
            continue
        path = account / "xhs-interaction.sqlite3"
        if not path.is_file() or path.is_symlink():
            continue
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            yield from db.execute("""SELECT op,action,note,receipt,started,state FROM xhs_action
                                    WHERE bot=?""", (account.name,))


def _archive(db, rows):
    db.execute("""CREATE TABLE IF NOT EXISTS xhs_detached_history (
        operation_hash TEXT PRIMARY KEY, action TEXT, note TEXT, receipt TEXT, started REAL, state TEXT)""")
    for op, action, note, receipt, started, state in rows:
        if action not in ("publish", "comment", "reply", "outsource", "favorite", "like"):
            continue
        if state not in ("submitted", "private", "public", "pending", "published", "observed",
                         "verified", "rejected", "unknown"):
            state = "unknown"
        ids = [s if re.fullmatch("[a-f0-9]{24}", str(s)) else None for s in (note, receipt)]
        db.execute("INSERT OR IGNORE INTO xhs_detached_history VALUES (?,?,?,?,?,?)",
                   (sha256(op.encode()).hexdigest(), action, *ids,
                    started if type(started) in (float, int) else None, state))


def detach_xhs(path, source_private=None):
    """Run only on a snapshot copy or an inactive restore, never on the live instance."""
    actions = _actions(source_private) if source_private is not None else iter(())
    first = next(actions, None)
    if first is None and not path.exists():
        return
    path.parent.mkdir(exist_ok=True, parents=True)
    with closing(sqlite3.connect(path)) as db, db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if first:
            _archive(db, (first,))
            _archive(db, actions)
        if "xhs_dispatch" in tables:
            _archive(db, db.execute("""SELECT id,'publish',native_id,NULL,started,outcome FROM xhs_dispatch"""))
        if "publication" not in tables:
            return
        db.execute("""CREATE TEMP TABLE detached AS SELECT id,approval FROM publication
                      WHERE json_extract(body,'$.kind')='xhs_note'""")
        has_drafts = db.execute("SELECT 1 FROM detached").fetchone()
        has_dispatch = "xhs_dispatch" in tables and db.execute("SELECT 1 FROM xhs_dispatch").fetchone()
        if not has_drafts and not has_dispatch:
            return
        db.execute("PRAGMA secure_delete=ON")
        if has_dispatch:
            db.execute("DELETE FROM xhs_dispatch")
        if "publication_approval_event" in tables:
            db.execute("DELETE FROM publication_approval_event WHERE event IN (SELECT approval FROM detached)")
        for name in ("publication_version", "publication_image_asset", "publication_preview",
                     "publication_reading_ref", "publication"):
            if name in tables:
                db.execute(f"DELETE FROM {name} WHERE id IN (SELECT id FROM detached)")
        db.commit()
        db.execute("VACUUM")


def _change(path, tables):
    if not path.is_file():
        return
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        present = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table, statements in tables.items():
            if table in present:
                for statement in statements:
                    db.execute(statement)
        if "bili_access" in present:
            fields = {row[1] for row in db.execute("PRAGMA table_info(bili_access)")}
            reset = ["revision=revision+1", "explicit_read=0", "dm_grant=0", "mutual_until=0"]
            optional = {"recommend_grant": "0", "chat_binding": "''", "dm_revision": "dm_revision+1",
                        "bot_follows": "0", "relationship_until": "0"}
            reset.extend(f"{field}={value}" for field, value in optional.items() if field in fields)
            db.execute("UPDATE bili_access SET " + ", ".join(reset))
        if "invitations" in present and "context" in {
                row[1] for row in db.execute("PRAGMA table_info(invitations)")}:
            db.execute("DELETE FROM invitations WHERE context IS NOT NULL")


def suspend_external_authority(private):
    """Retain receipts and read tasks while requiring fresh authority for external effects."""

    from fat_fish_management.desktop_platforms import BILI_DISABLED, publish_json

    private.mkdir(exist_ok=True)
    settings = private / "ffa-bilibili-runtime.json"
    runtime = json.loads(settings.read_text(encoding="utf-8")) if settings.is_file() else {}
    runtime.pop("FFA_BILI_WHALE_PROFILE_DIR", None)
    runtime[BILI_DISABLED] = "1"
    publish_json(settings, runtime)
    detach_xhs(private / "ffa-external-operations.db")

    _change(private / "ffa-identities-v2.sqlite3", {
        "identity_binding_outbox": ("DELETE FROM identity_binding_outbox",),
    })
    _change(private / "ffa-external-operations.db", {
        "publication": ("""
            UPDATE publication SET state='draft', approval=NULL, expires=NULL
            WHERE state IN ('previewed','approved')
        """,),
        "publication_preview": ("""
            DELETE FROM publication_preview WHERE id IN (
                SELECT id FROM publication WHERE state='draft'
            )
        """,),
        "publication_daily_policy": ("""
            UPDATE publication_daily_policy SET revision=revision+1, timezone=NULL, scopes='[]', expires=NULL
            WHERE scopes!='[]'
        """,),
    })
    _change(private / "ffa-external-policy.db", {
        "interaction_policy": ("UPDATE interaction_policy SET enabled=0, revision=revision+1 WHERE enabled=1",),
    })
    _change(private / "ffa-external-reads.db", {
        "external_explore_plan": ("UPDATE external_explore_plan SET enabled=0, revision=revision+1 WHERE enabled=1",),
        "external_reply_watch": ("UPDATE external_reply_watch SET config=NULL, revision=revision+1 WHERE config IS NOT NULL",),
        "external_recommendation_plan": (
            "UPDATE external_recommendation_plan SET config=NULL, revision=revision+1 WHERE config IS NOT NULL",
        ),
        "external_share_offer": ("DELETE FROM external_share_offer",),
        "external_discovery_delivery": ("DELETE FROM external_discovery_delivery",),
        "external_read_task": ("""
            UPDATE external_read_task SET state='cancelled', checkpoint=NULL, result=NULL
            WHERE state IN ('queued','leased','cancelling') AND (
                json_type(payload, '$.daily_summary') IS NOT NULL
                OR json_type(payload, '$.reply_auto_revision') IS NOT NULL
                OR json_type(payload, '$.account_reply') IS NOT NULL
                OR json_extract(payload, '$.exploration.deliver_on_complete') = 1
                OR json_extract(payload, '$.exploration.batch_parent') IN (
                    SELECT id FROM external_read_task
                    WHERE json_extract(payload, '$.exploration.deliver_on_complete') = 1
                )
                OR json_type(payload, '$.audio_transcription') IS NOT NULL
                OR json_type(payload, '$.vision_analysis') IS NOT NULL
                OR json_type(payload, '$.recommendation') IS NOT NULL
            )
        """,),
        "external_lease_guard": ("""
            DELETE FROM external_lease_guard WHERE token IN (
                SELECT token FROM external_read_task WHERE state='cancelled'
            )
        """,),
        "external_lease_owner": ("""
            DELETE FROM external_lease_owner WHERE token IN (
                SELECT token FROM external_read_task WHERE state='cancelled'
            )
        """,),
    })
    _change(private / "ffa-external-reads.db", {
        "external_read_task": ("""
            UPDATE external_read_task SET token=NULL, lease_until=NULL
            WHERE state='cancelled' AND token IS NOT NULL
        """,),
    })
