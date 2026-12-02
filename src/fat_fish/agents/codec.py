"""Canonical representations used by connector approvals and intents."""
import json
import unicodedata


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def normalize(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())
