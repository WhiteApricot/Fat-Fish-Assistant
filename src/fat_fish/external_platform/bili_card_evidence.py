"""Validated provenance for reusing evidence from an exact Bilibili content card."""

from dataclasses import asdict
from hashlib import sha256
import json
import re

from fat_fish.memory.experience import sensitive_information


MAX_CARD_MATERIAL_BYTES = 36_000
_PROVENANCE_FIELDS = {"kind", "native_id", "authentication", "coverage", "material", "version"}


def _safe_material(value):
    return (isinstance(value, str) and 0 < len(value.encode()) <= MAX_CARD_MATERIAL_BYTES
            and value.strip() and not sensitive_information(value)
            and "[已隐藏授权链接]" not in value)


def _version(*parts):
    payload = json.dumps(parts, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)
    return sha256(payload.encode()).hexdigest()


def card_provenance(value, url, scope_kind):
    """Check the stored shape and enforce public/private separation again on lookup."""
    from fat_fish.integrations.bilibili_read import resolve

    reference = resolve(url) if isinstance(url, str) else None
    if (reference is None or reference.url != url or not isinstance(value, dict)
            or set(value) != _PROVENANCE_FIELDS
            or (value["kind"], value["native_id"]) != (reference.kind, reference.native_id)
            or value["authentication"] not in (("anonymous", "verified_bot") if scope_kind == "private" else ("anonymous",))
            or value["coverage"] not in (("dynamic_body",) if reference.kind == "dynamic"
                                          else ("public_video_description", "video_subtitles") if reference.kind == "video"
                                          else ())
            or not isinstance(value["version"], str) or not re.fullmatch(r"[a-f0-9]{64}", value["version"])
            or not _safe_material(value["material"])):
        return None
    return value


def evidence_versions(reference, result):
    """Yield current independently verified material and its source fingerprint."""
    if (not isinstance(result, dict) or result.get("source") != asdict(reference)
            or result.get("status") not in ("partial", "complete")):
        return
    auth = result.get("authentication")
    if auth not in ("anonymous", "verified_bot"):
        return
    metadata = result.get("metadata")
    if not isinstance(metadata, dict):
        return
    if reference.kind == "dynamic":
        material = result.get("text")
        if result.get("status") == "complete" and result.get("body_available") is True and _safe_material(material):
            yield {"kind": reference.kind, "native_id": reference.native_id, "authentication": auth,
                   "coverage": "dynamic_body", "material": material,
                   "version": _version(reference.native_id, metadata.get("author_id"),
                                       metadata.get("published_at"), material)}
        return
    if reference.kind != "video":
        return
    description = result.get("description")
    if auth == "anonymous" and _safe_material(description) and metadata.get("aid") and metadata.get("first_cid"):
        yield {"kind": reference.kind, "native_id": reference.native_id, "authentication": auth,
               "coverage": "public_video_description", "material": description,
               "version": _version(reference.native_id, metadata["aid"], metadata["first_cid"], description)}
    material = result.get("text")
    if (result.get("status") == "complete" and result.get("reading_mode") in ("public_subtitles", "account_subtitles")
            and result.get("truncated") is not True and _safe_material(material)
            and metadata.get("aid") and metadata.get("first_cid")):
        yield {"kind": reference.kind, "native_id": reference.native_id, "authentication": auth,
               "coverage": "video_subtitles", "material": material,
               "version": _version(reference.native_id, metadata["aid"], metadata["first_cid"], material)}


def preferred_card_provenance(reference, result, scope_kind):
    versions = [item for item in evidence_versions(reference, result)
                if card_provenance(item, reference.url, scope_kind) is not None]
    # Public video cards keep the cheap independently revalidatable description.
    return (versions[0] if scope_kind == "public" else versions[-1]) if versions else None
