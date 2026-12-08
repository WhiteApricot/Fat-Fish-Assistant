"""External relationship, DM and explicit sharing gates."""

from dataclasses import dataclass
from enum import Enum


class Role(Enum):
    OWNER = "owner"
    ADMITTED = "admitted"
    VISITOR = "visitor"


class Channel(Enum):
    BILIBILI_DM = "bilibili_dm"
    BILIBILI_MENTION = "bilibili_mention"
    QQ = "qq"
    LARK = "lark"


@dataclass(frozen=True)
class Admission:
    authenticated: bool
    owner: bool = False
    explicit_grant: bool = False
    verified_mutual: bool = False
    revoked: bool = False
    recommendation_granted: bool = False

    @property
    def role(self):
        if not self.authenticated or self.revoked:
            return Role.VISITOR
        if self.owner:
            return Role.OWNER
        return Role.ADMITTED if self.explicit_grant or self.verified_mutual else Role.VISITOR

    @property
    def may_recommend(self):
        return self.role is Role.OWNER or (self.role is Role.ADMITTED and self.recommendation_granted)


def may_dm(admission, *, conversation_granted, reachable, proactive):
    if not admission.authenticated or admission.revoked or not conversation_granted or not reachable:
        return False
    return not proactive or admission.role is not Role.VISITOR


@dataclass(frozen=True)
class Destination:
    principal: str
    channel: Channel
    address: str
    verified: bool
    authorized: bool
    reachable: bool


def resolve_share(*, actor, recipient, channel, destination):
    """Accept only the pre-authorized destination for the actual recipient."""
    if actor.role is Role.VISITOR:
        raise PermissionError("share actor not admitted")
    if not recipient or not isinstance(channel, Channel):
        raise ValueError("share target not specified")
    if destination is None or destination.principal != recipient or destination.channel is not channel:
        raise PermissionError("recipient or channel unavailable")
    if not destination.address or not all((destination.verified, destination.authorized, destination.reachable)):
        raise PermissionError("destination not verified, authorized and reachable")
    return destination.address


@dataclass(frozen=True)
class InteractionPolicy:
    enabled: bool = False
    revision: int = 0

    scope: str = ""

    @property
    def mode(self):
        return (self.scope or "restricted") if self.enabled else "off"

    def change(self, actor: Admission, enabled: bool | str):
        if actor.role is not Role.OWNER:
            raise PermissionError("interaction toggle requires owner")
        mode = ("restricted" if enabled else "off") if isinstance(enabled, bool) else enabled
        if mode not in ("off", "restricted", "full"):
            raise ValueError("Unknown interaction mode")
        if mode == self.mode:
            return self
        return InteractionPolicy(mode != "off", self.revision + 1, "full" if mode == "full" else "")

    def allows(self, *, revision: int, capability_allowed: bool, privacy_checked: bool,
               rate_allowed: bool) -> bool:
        return (self.enabled and revision == self.revision and capability_allowed
                and privacy_checked and rate_allowed)
