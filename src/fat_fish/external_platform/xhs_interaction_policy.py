"""Verified inputs to the XHS write ledger. Nothing here accepts chat messages."""

from dataclasses import asdict, dataclass
import hashlib
import json

from fat_fish.external_platform.interaction_settings import valid_reply_quota
from fat_fish.external_platform.xhs_interaction_evidence import Detail, native_id


def fingerprint(*fields):
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True)
class Evidence:
    """Fresh authoritative state obtained for the signed-in account."""

    detail: Detail
    bot: str
    public: bool = False
    mentions: frozenset[tuple[str, str]] = frozenset()
    liked: bool | None = None
    favorited: bool | None = None
    official: str | None = None   # resolved native mention capability, never display text


@dataclass(frozen=True)
class Inquiry:
    """Only closed public gap categories can become an automatic question."""

    task: str
    gap: str
    owner_private: bool = False
    reread: bool = False
    unresolved: bool = False
    prohibited: bool = False

    def question(self):
        if (not self.task or self.owner_private is not True or self.reread is not True
                or self.unresolved is not True or self.prohibited is not False):
            return None
        return {
            "image": "请问这篇笔记的图片中还有哪些关键细节？请注明图序。",
            "comments": "请问作者在评论中还补充了哪些信息？请注明出处。",
            "complex": "请结合图文和作者的公开补充梳理这篇笔记的要点，注明依据和不确定处。",
            "transfer": "请问这篇笔记中各段路线如何换乘？请注明依据和不确定处。",
        }.get(self.gap)


@dataclass(frozen=True)
class Intent:
    operation: str
    action: str
    note: str
    author: str
    revision: int
    body: str = ""
    parent: str | None = None
    target: str | None = None
    scope: str = ""   # opaque original recipient/session key
    inquiry: Inquiry | None = None
    mention: str | None = None

    def digest(self, bot):
        return fingerprint(bot, asdict(self))


@dataclass(frozen=True)
class Policy:
    mode: str = "off"
    revision: int = 0
    authors: frozenset[str] = frozenset()
    blocked: frozenset[str] = frozenset()
    automatic: frozenset[str] = frozenset()
    known: frozenset[str] = frozenset()
    owners: frozenset[str] = frozenset()
    stranger_limit: int = 3
    known_limit: int = 100
    daily_comments: int = 20
    cooldown: int = 60
    outsource: str = "off"
    outsource_daily: int = 3
    outsource_authors: frozenset[str] = frozenset()
    official: str | None = None
    grant_owner: str = ""
    grant_room: str = ""

    def __post_init__(self):
        for value in (self.revision, self.stranger_limit, self.known_limit, self.daily_comments,
                      self.cooldown, self.outsource_daily):
            if not valid_reply_quota(value):
                raise ValueError("invalid XHS policy limit")
        if (self.mode not in ("off", "restricted", "full")
                or self.outsource not in ("off", "manual", "auto")
                or self.outsource_daily > 3):
            raise ValueError("invalid XHS policy mode")
        if not isinstance(self.automatic, frozenset) or not self.automatic <= {
                "reply", "comment", "like", "favorite"}:
            raise ValueError("invalid automatic actions")
        for group in (self.authors, self.blocked, self.known, self.owners, self.outsource_authors):
            if not isinstance(group, frozenset):
                raise ValueError("expected immutable account set")
            for account in group:
                native_id(account)
        if self.official is not None:
            native_id(self.official)

    def permits(self, intent, evidence, *, manual):
        detail = evidence.detail
        bot = evidence.bot
        if (not intent.operation or intent.revision != self.revision or self.mode == "off"
                or evidence.public is not True or detail.id != intent.note
                or intent.author != detail.author or detail.author in self.blocked
                or (self.mode == "restricted" and detail.author != bot
                    and detail.author not in self.authors
                    and detail.author not in self.owners)):
            return False
        action = intent.action
        if action == "outsource":
            return bool(
                intent.inquiry and intent.scope and intent.body
                and intent.inquiry.question() == intent.body
                and intent.parent is None and intent.target is None
                and self.official and self.official not in self.blocked and self.official != bot
                and intent.mention == evidence.official == self.official
                and self.outsource == ("manual" if manual else "auto")
                and (detail.author == bot or detail.author in self.outsource_authors)
            )
        if (intent.mention is not None or intent.inquiry is not None
                or (not manual and action not in self.automatic)):
            return False
        if action == "reply":
            parent = detail.comments.get(intent.parent)
            if (not parent or parent.author != intent.target or parent.author in self.blocked
                    or parent.author in (bot, self.official, evidence.official)
                    or not intent.body.strip()):
                return False
            if manual:
                return detail.valid_chain(parent.id)
            return bool(detail.relation(parent.id, bot, verified_mentions=evidence.mentions))
        if intent.parent is not None or intent.target is not None:
            return False
        if action == "comment":
            return bool(intent.body.strip())
        if action == "like":
            return not intent.body and evidence.liked is False
        return action == "favorite" and not intent.body and evidence.favorited is False
