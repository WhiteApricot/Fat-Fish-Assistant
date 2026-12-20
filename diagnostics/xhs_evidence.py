"""Offline N07 feasibility checks on a single native note detail, never dispatches."""

from dataclasses import dataclass
import re


def native_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{24}", value):
        raise ValueError("missing or ambiguous native ID")
    return value


def user_id(user):
    return native_id(user.get("userId") if isinstance(user, dict) else None)


@dataclass(frozen=True)
class Comment:
    id: str
    author: str
    body: str
    parent: str | None
    target: str | None
    active: bool


class Detail:
    """An observed slice of the web note. A missing comment proves nothing."""

    def __init__(self, data, expected_note):
        note = data["note"]
        self.id = native_id(note["noteId"])
        if self.id != native_id(expected_note):
            raise ValueError("wrong note")
        self.author = user_id(note["user"])
        self.title = note["title"]
        self.body = note["desc"]
        self.images = tuple((x["width"], x["height"]) for x in note["imageList"])
        self.comments = {}
        self.roots = {}
        for root in data["comments"]["list"]:
            if "subComments" not in root:
                raise ValueError("missing thread boundary")
            self._add(root, None)
            for child in root["subComments"]:
                self._add(child, root["id"])

    def _add(self, raw, root):
        cid = native_id(raw["id"])
        if raw["noteId"] != self.id or cid in self.comments:
            raise ValueError("foreign or duplicate comment")
        parent = target = None
        link = raw.get("targetComment")
        if root is not None or link is not None:
            if root is None or not isinstance(link, dict):
                raise ValueError("missing or conflicting parent")
            parent = native_id(link["id"])
            target = user_id(link["userInfo"])
            if cid == parent:
                raise ValueError("self reference")
        status = raw.get("status")
        active = (type(status) is int and status == 0 and raw.get("invalid") is False
                  and isinstance(raw.get("content"), str) and bool(raw["content"].strip()))
        self.comments[cid] = Comment(cid, user_id(raw["userInfo"]), raw["content"],
                                     parent, target, active)
        self.roots[cid] = root or cid

    def relation(self, cid, bot, *, verified_mentions=()):
        """Classify relationship only. Visibility, policy and quota are separate."""
        bot = native_id(bot)
        child = self.comments.get(cid)
        if not child or not child.active or child.author == bot:
            return None
        current = child
        seen = set()
        while current.parent is not None:
            seen.add(current.id)
            parent = self.comments.get(current.parent)
            if (not parent or parent.id in seen or not parent.active
                    or parent.author != current.target
                    or self.roots[parent.id] != self.roots[cid]):
                return None
            current = parent
        if child.parent is not None and child.target == bot:
            return "direct"
        # The caller must verify native mention IDs against this exact comment.
        # No mention inference from text, nickname, notification tab or unread count.
        if (cid, bot) in verified_mentions:
            return "mention"
        if child.parent is None and self.author == bot:
            return "own_note"
        return None

    def observe(self, bot, text, parent=None):
        """Match one observed comment. This does not establish public visibility."""
        bot = native_id(bot)
        if not isinstance(text, str) or not text.strip():
            return None
        if parent is not None and parent not in self.comments:
            return None
        found = [c for c in self.comments.values()
                 if c.author == bot and c.body == text and c.parent == parent
                 and (parent is None or (c.target == self.comments[parent].author
                      and self.roots[c.id] == self.roots[parent]))]
        return found[0] if len(found) == 1 else None


def review_action(action, *, evidence_complete, trusted_relation):
    """Constrain model suggestions before presenting an internal draft."""
    if action == "reply" and trusted_relation not in ("direct", "mention", "own_note"):
        return "skip"
    if action in ("reply", "answer", "draft"):
        return action if evidence_complete is True else "unknown"
    return action if action in ("skip", "unknown") else "skip"
