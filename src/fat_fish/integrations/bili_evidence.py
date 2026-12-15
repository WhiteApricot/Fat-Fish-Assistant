"""The evidence document shared by chat, exploration, and Bilibili card publication."""

from typing import Literal, TypedDict


class EvidenceSource(TypedDict):
    kind: Literal["video", "dynamic", "article"]
    native_id: str
    url: str


class VideoPart(TypedDict, total=False):
    number: int
    cid: str
    title: str
    duration_seconds: float


class ReadingMetadata(TypedDict, total=False):
    title: str
    author_id: str
    aid: str
    first_cid: str
    parts: list[VideoPart]
    part_count: int
    duration_seconds: float
    published_at: str
    comment_target: dict


class BiliEvidence(TypedDict, total=False):
    source: EvidenceSource
    status: str
    authentication: Literal["anonymous", "verified_bot"]
    transport_authentication: Literal["anonymous", "verified_bot"]
    visibility: Literal["public"]
    reading_mode: str
    coverage: str
    subtitle_read: str
    text: str
    description: str
    metadata: ReadingMetadata
    body_available: bool
    collected_at: str
    reason: str
    truncated: bool
    body_field: str
    failure_code: str
    read_throttled: bool
    account_read_failure: dict
    authenticated_read_status: str
    part: int
    subtitle_track: dict
    comments: dict


def matches_source(document: BiliEvidence, reference) -> bool:
    source = document.get("source")
    return (isinstance(source, dict) and source.get("kind") == reference.kind
            and source.get("native_id") == reference.native_id and source.get("url") == reference.url)


def video_signature(document: BiliEvidence) -> dict:
    """Checkpoint identity, including each part, independent of readable material."""
    metadata = document.get("metadata", {})
    return {name: metadata.get(name) for name in ("aid", "parts", "part_count", "duration_seconds")}
