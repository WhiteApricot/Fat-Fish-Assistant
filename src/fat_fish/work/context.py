"""File references and bounded plain-text excerpts for same-chat Work context."""
from dataclasses import dataclass
import hashlib
import json
import re
from pathlib import Path

from fat_fish.communication.model import Account, Outgoing
from fat_fish.memory.experience import sensitive_information


@dataclass(frozen=True)
class ReceivedWorkFile:
    filename: str
    excerpt: str = ""


@dataclass(frozen=True)
class WorkFileReply(Outgoing):
    excerpt: str = ""


@dataclass(frozen=True)
class WorkGroupPopup(Outgoing):
    actor: Account | None = None


@dataclass(frozen=True)
class WorkGroupScreenshot(Outgoing):
    actor: Account | None = None


@dataclass(frozen=True)
class WorkAgentReply(Outgoing):
    actor: Account | None = None
    native_chat_id: str | None = None


def task_reply(row, actor, room, text, *, kind=WorkAgentReply):
    """Carry the immutable task's native source only on its original private route."""
    if room.kind.value != "private" or room.provider.platform not in {"qq", "lark"}:
        return Outgoing(text)
    origin = json.loads(row["origin"])
    return kind(text, reply_to=origin.get("native_message_id"), actor=actor,
                native_chat_id=origin.get("native_chat_id"))


def public_agent_artifact(result):
    """Identify engine-authored public Markdown independently of the edit patch."""
    if not isinstance(result, dict):
        return None
    artifact = result.get("public_report") or result.get("artifact")
    if (isinstance(artifact, dict) and artifact.get("filename") == "agent-reply.md"
            and artifact.get("content_type") in ("text/markdown", "text/plain", "application/octet-stream")):
        return artifact


_AGENT_FOOTER = re.compile(
    r"\n---\n\n- 模型 `([A-Za-z0-9_.-]{1,120})`\n- 思考强度 `([A-Za-z0-9_.-]{1,120})`\n?\Z"
)


def inline_agent_report(artifact, stored):
    """Read the verified public answer, never a truncated summary or an edit patch."""
    if (not stored or stored.get("filename") != "agent-reply.md"
            or any(stored.get(k) != artifact.get(k) for k in ("filename", "size", "sha256"))
            or not isinstance(stored.get("size"), int) or not 0 < stored["size"] <= 65536):
        return None
    try:
        with Path(stored["path"]).open("rb") as stream:
            raw = stream.read(stored["size"] + 1)
        if len(raw) != stored["size"] or hashlib.sha256(raw).hexdigest() != stored.get("sha256"):
            return None
        body = raw.decode("utf-8-sig").replace("\r\n", "\n")
    except (OSError, UnicodeError):
        return None
    footer = _AGENT_FOOTER.search(body)
    metadata = ""
    if footer:
        body = body[:footer.start()]
        metadata = f"\n\n模型：{footer[1]}\n思考强度：{footer[2]}"
    body = body.rstrip("\n")
    if not body.strip() or len(body) > 1500 or "\x00" in body:
        return None
    return "Agent回复：" + body + metadata


def artifact_excerpt(result, stored):
    """Use a Worker excerpt only for the matching delivered file."""
    artifact = result.get("artifact") if isinstance(result, dict) else None
    if (isinstance(artifact, dict) and "file_excerpt" in result
            and stored.get("sha256") and all(artifact.get(key) == stored.get(key)
                                            for key in ("artifact_id", "filename", "sha256", "size"))):
        text = result["file_excerpt"]
        if isinstance(text, str) and len(text) <= 600 and "\x00" not in text and not sensitive_information(text):
            return text.strip()
        return ""
    return text_excerpt(stored["filename"], stored["path"])


def text_excerpt(filename, path):
    if Path(filename).suffix.lower() not in {".txt", ".md", ".csv", ".tsv", ".json", ".log"}:
        return ""
    try:
        with Path(path).open("rb") as source:
            data = source.read(2048)
        text = data.decode("utf-8-sig").strip()
    except (OSError, UnicodeError, ValueError):
        return ""
    if "\x00" in text or sensitive_information(text):
        return ""
    return text[:600]


class WorkClarification(str):
    """A concrete parameter correction can be delivered as a single system reply."""


class WorkInputQuestion(WorkClarification):
    """The user needs to supply one more piece of input."""


class WorkFileArgumentError(ValueError):
    pass
