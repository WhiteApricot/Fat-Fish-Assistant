"""Offline review of model suggestions using the production evidence parser."""

from fat_fish.external_platform.xhs_interaction_evidence import Detail as Detail


def review_action(action, *, evidence_complete, trusted_relation):
    """Constrain model suggestions before presenting an internal draft."""
    if action == "reply" and trusted_relation not in ("direct", "mention", "own_note"):
        return "skip"
    if action in ("reply", "answer", "draft"):
        return action if evidence_complete is True else "unknown"
    return action if action in ("skip", "unknown") else "skip"
