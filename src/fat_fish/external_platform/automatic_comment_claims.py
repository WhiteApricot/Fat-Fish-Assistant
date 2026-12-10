"""One publication claim for both kinds of automatic top-level comment."""

from contextlib import closing
from pathlib import Path
import sqlite3

from fat_fish.external_platform.bili_comment_post import CommentIntent


def claim_top_level(connection, account, intent, route, operation):
    if (not isinstance(intent, CommentIntent) or intent.root is not None
            or not CommentIntent._id(account) or route not in {"review", "scheduled_mention"}
            or not isinstance(operation, str) or not operation):
        raise ValueError("Invalid automatic top-level comment")
    return _record(connection, account, intent.comment_type, intent.oid, intent.target, route, operation)


def _record(connection, account, comment_type, oid, target, route, operation):
    return connection.execute("""
        INSERT OR IGNORE INTO publication_top_level_comment
            (account, comment_type, oid, target, route, operation) VALUES (?,?,?,?,?,?)
    """, (account, comment_type, oid, target, route, operation)).rowcount == 1


def import_prior_claims(connection, shares):
    """Project prior uncertain or sent comments before the current workers can send."""
    if connection.execute("SELECT 1 FROM publication_top_level_import WHERE id=1").fetchone():
        return
    epoch = connection.execute("SELECT started FROM publication_top_level_epoch WHERE id=1").fetchone()[0]
    reviews = connection.execute("""
        SELECT c.account, json_extract(p.body,'$.comment_type'), json_extract(p.body,'$.oid'), c.target, c.id
        FROM publication_autonomous_comment c JOIN publication p USING(id)
        WHERE c.reserved<? AND p.state IN ('unknown','succeeded') ORDER BY c.reserved,c.id
    """, (epoch,)).fetchall()
    for account, business, oid, target, operation in reviews:
        _record(connection, account, business, oid, target, "review", operation)

    shares = Path(shares)
    if shares.is_file():
        with closing(sqlite3.connect(shares.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as source:
            if source.execute("SELECT 1 FROM sqlite_master WHERE name='external_share_operation'").fetchone():
                mentions = source.execute("""
                    SELECT json_extract(s.mention_intent,'$.account'), json_extract(s.mention_intent,'$.comment_type'),
                           json_extract(s.mention_intent,'$.oid'), json_extract(s.mention_intent,'$.target'), s.token
                    FROM external_share_operation s JOIN external_share_offer o USING(token)
                    WHERE s.channel='bilibili_mention' AND s.state IN ('unknown','submitted') AND s.created<?
                      AND json_extract(o.evidence,'$.scheduled_channel')='bilibili_mention'
                    ORDER BY s.created,s.token
                """, (epoch,))
                for account, business, oid, target, operation in mentions:
                    _record(connection, account, business, oid, target, "scheduled_mention", operation)
    connection.execute("INSERT INTO publication_top_level_import VALUES (1)")
