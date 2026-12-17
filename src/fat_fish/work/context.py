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
    file_scope: str = ""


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


def artifact_evidence(result, stored):
    """Bind reading coverage to the same artifact that is being delivered."""
    artifact = result.get("artifact") if isinstance(result, dict) else None
    if (not isinstance(artifact, dict) or not stored.get("sha256")
            or any(artifact.get(k) != stored.get(k) for k in ("artifact_id", "filename", "sha256", "size"))):
        return {}
    size = stored["size"]
    complete = False
    chars = lines = None
    text = result.get("file_excerpt")
    if "file_excerpt" not in result:
        text = text_excerpt(stored["filename"], stored["path"])
    elif type(result.get("file_complete")) is bool:
        chars, lines = result.get("file_chars"), result.get("file_lines")
        if type(chars) is not int or chars < 0 or type(lines) is not int or not 0 <= lines <= chars:
            chars = lines = None
        complete = (result["file_complete"] and isinstance(text, str) and chars == len(text)
                    and lines == len(text.splitlines()))
    elif not isinstance(text, str) or len(text) > 600:
        return {}
    if not isinstance(text, str) or not text or len(text) > 4096 or "\x00" in text or sensitive_information(text):
        return {}
    scope = "已读取全部可提取文本" if complete else "仅有部分文本，不能据此断定其余内容"
    if chars is not None:
        scope += f"。全文共 {chars} 字符、{lines} 行"
    return dict(file_excerpt=text, file_complete=complete, file_chars=chars, file_lines=lines,
                file_bytes=size, file_scope=scope)


def artifact_excerpt(result, stored):
    if not stored.get("sha256") and "file_excerpt" not in result:
        return text_excerpt(stored["filename"], stored["path"])
    return artifact_evidence(result, stored).get("file_excerpt", "")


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
