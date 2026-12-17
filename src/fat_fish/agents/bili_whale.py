"""Map trusted DSH host observations. This module opens no network connections."""
from datetime import datetime
import hashlib
import re
import math

from fat_fish.agents.registry import Manifest, Risk, Tool, ToolResult
from fat_fish.communication.model import key
from fat_fish.integrations.bilibili_read import dynamic_timestamp
from fat_fish.memory.activity import ActivityKind
from fat_fish.agents.codec import encode


MANIFEST = Manifest("dsh-bili-whale", "dsh",
                    ("node", "sessionController", "webServer", "connection"),
                    (Tool("browse", ActivityKind.BROWSE, Risk.READ),
                     Tool("video-content", ActivityKind.READ, Risk.READ),
                     Tool("diary", ActivityKind.READ, Risk.READ),
                     Tool("comment", ActivityKind.COMMENT, Risk.WRITE)),
                    revision="8b0009f8ce2ebdc421afcb2e727b19ac18912ec6",
                    repository="https://github.com/Alterssss/dsh-bili-whale")


class BiliWhaleObservations:
    """Adapter for locally verified tool/diary results, never notification text."""

    def __init__(self, registry, handle):
        self.registry = registry
        self.handle = handle

    def submit(self, *, command, receipt_id, bvid, occurred, title, evidence):
        if command not in {"browse", "video-content", "diary"}:
            raise ValueError("Publication outcomes must come from the operation connector")
        if not re.fullmatch(r"BV[A-Za-z0-9]{10}", bvid):
            raise ValueError("Invalid Bilibili video ID")
        if not isinstance(receipt_id, str) or not 0 < len(receipt_id) <= 160:
            raise ValueError("Stable host receipt required")
        event_id = hashlib.sha256(key(command, receipt_id, bvid).encode()).hexdigest()
        label = {"browse": "浏览发现", "video-content": "读取视频", "diary": "记录日记"}[command]
        return self.registry.observe(self.handle, command, event_id=event_id, occurred=occurred,
                                     summary=f"{label} {bvid} {title[:300]}", evidence=evidence)


    def submit_diary(self, row, *, receipt_id, evidence):
        # Upstream whale-log.jsonl stores at/kind/target/note. The note is
        # evidence of a diary entry only, including entries claiming a publish.
        if not isinstance(row, dict) or not {"at", "kind", "target", "note"} <= row.keys():
            raise ValueError("Invalid upstream diary record")
        at = datetime.fromisoformat(row["at"])
        if at.tzinfo is None:
            raise ValueError("Diary record must carry a timezone")
        target = row["target"]
        if not isinstance(target, str):
            raise ValueError("Missing diary video target")
        bvid = target.removeprefix("BV:")
        kind = row["kind"]
        if not isinstance(kind, str) or not re.fullmatch(r"[a-z0-9_-]{1,40}", kind):
            kind = "event"
        return self.submit(command="diary", receipt_id=receipt_id, bvid=bvid,
                           occurred=at.timestamp(), title="类型=" + kind,
                           evidence=evidence)


def comment_result(response, *, go, exit_code, target, account, checked_at, message,
                   root=None, parent=None, verified_reply=None):
    # The host obtains these independently through the command and read-back API.
    if (not go or not isinstance(response, dict) or type(response.get("code")) is not int
            or not isinstance(target, str) or not re.fullmatch(r"BV[A-Za-z0-9]{10}", target)
            or not isinstance(account, str) or not account
            or not isinstance(message, str) or not message
            or ((root is None) != (parent is None))
            or any(value is not None and (not isinstance(value, str) or
                   not re.fullmatch(r"[1-9][0-9]{0,31}", value)) for value in (root, parent))
            or not isinstance(checked_at, (int, float)) or not math.isfinite(checked_at) or checked_at <= 0):
        raise ValueError("Unverified comment outcome")
    code = response["code"]
    evidence = {"target": target, "account": account, "checked_at": checked_at}
    if code != 0:
        evidence.update(status="rejected", code=code)
        return ToolResult(False, f"视频评论被平台拒绝（{code}）", "bili:" + encode(evidence))
    data = response.get("data")
    reply = data.get("rpid_str", data.get("rpid")) if isinstance(data, dict) else None
    expected = {"target": target, "account": account, "reply": str(reply),
                "root": root, "parent": parent, "message": message, "public": True}
    if (exit_code != 0 or not re.fullmatch(r"[1-9][0-9]{0,31}", str(reply))
            or not isinstance(verified_reply, dict) or verified_reply.get("public") is not True
            or verified_reply != expected):
        raise ValueError("Comment outcome requires matching platform read-back")
    evidence.update(status="published", reply=str(reply), root=root, parent=parent,
                    message_sha256=hashlib.sha256(message.encode("utf-8")).hexdigest())
    return ToolResult(True, "已发布视频评论", "bili:" + encode(evidence))


def verified_text_dynamic(detail, *, dynamic_id, account, body, anonymous, submitted_at, checked_at):
    """Verify a public text publication from a separately checked detail response."""
    verified_session = (isinstance(detail, dict) and detail.get("transport_authentication") == "verified_bot"
                        and detail.get("visibility") == "public")
    anonymous_read = (anonymous is True and isinstance(detail, dict)
                      and detail.get("transport_authentication", "anonymous") == "anonymous")
    if (not (anonymous_read or verified_session) or type(detail.get("code")) is not int
            or detail["code"] != 0 or not isinstance(body, str) or not body
            or any(not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,31}", value)
                   for value in (dynamic_id, account))
            or any(type(value) not in {int, float} or not math.isfinite(value)
                   for value in (submitted_at, checked_at)) or not 0 < submitted_at <= checked_at):
        raise ValueError("Unverified dynamic outcome")

    def mapping(parent, key):
        value = parent.get(key)
        return value if isinstance(value, dict) else {}

    item = mapping(mapping(detail, "data"), "item")
    modules = mapping(item, "modules")
    author = mapping(modules, "module_author")
    dynamic = mapping(modules, "module_dynamic")
    description = mapping(dynamic, "desc")
    published_at = dynamic_timestamp(author.get("pub_ts"))
    if (item.get("id_str") != dynamic_id or item.get("type") != "DYNAMIC_TYPE_WORD"
            or str(author.get("mid")) != account or dynamic.get("major") is not None
            or dynamic.get("additional") is not None or item.get("orig") is not None
            or description.get("text") != body or published_at is None
            or not math.floor(submitted_at) <= published_at <= math.floor(checked_at)):
        raise ValueError("Dynamic outcome requires matching public read-back")
    evidence = {"dynamic": dynamic_id, "account": account, "checked_at": checked_at,
                "published_at": published_at, "body_sha256": hashlib.sha256(body.encode()).hexdigest()}
    if verified_session:
        evidence["transport_authentication"] = "verified_bot"
    source = detail.get("readback_source")
    if source in ("public_page_plain_text", "public_page_canonical_links"):
        evidence["readback_source"] = source
    return ToolResult(True, "已核验公开文本动态", "bili:" + encode(evidence))
