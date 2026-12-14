"""Authorized memory evidence returned by FFA queries."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Evidence:
    memory_id: str
    text: str
    event_id: str
    source_kind: str
    occurred_at: float | None
    direct: bool
    scope: str
    revision: int
    speaker: str | None = None
    source_ref: str | None = None
    recipient: str | None = None
    purpose: str | None = None
    card_id: str | None = None
    card_version: int | None = None
    score: float | None = None
    semantic_score: float | None = None
    synopsis: str | None = None
    recorded_platform: str | None = None
    extraction_platform: str | None = None
    dashboard_corrected: bool = False
