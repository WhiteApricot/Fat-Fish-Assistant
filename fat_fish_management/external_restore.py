"""Suspend old external authorizations in a detached restore before it can run."""

from contextlib import closing
import sqlite3


def external_scratch(relative):
    parts = relative.casefold().split("/")
    return (len(parts) > 1 and parts[0] == "private" and
            (parts[1].startswith("ffa-dsh-") or parts[1] in {"ffa-public-audio", "ffa-public-vision"}))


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
            recommendation = ", recommend_grant=0" if "recommend_grant" in fields else ""
            bindings = ", chat_binding='', dm_suspended=1" if "dm_suspended" in fields else ""
            db.execute("""
                UPDATE bili_access SET revision=revision+1, explicit_read=0,
                    dm_grant=0, mutual_until=0
            """ + recommendation + bindings)
        if "invitations" in present and "context" in {
                row[1] for row in db.execute("PRAGMA table_info(invitations)")}:
            db.execute("DELETE FROM invitations WHERE context IS NOT NULL")


def suspend_external_authority(private):
    """Retain receipts and read tasks while requiring fresh authority for external effects."""

    _change(private / "ffa-mem0-identities.sqlite3", {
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
