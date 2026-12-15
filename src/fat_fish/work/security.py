"""FFA user identity is resolved locally and never sent over Work v1."""
from dataclasses import dataclass
import json

from fat_fish.communication.model import ChatKind
from fat_fish.core.identity import Role
from .effects import validate as validate_effect
from .screens import window_target

TRUSTED_GROUP = "trusted_group"


@dataclass(frozen=True)
class Requester:
    principal: str
    account: str
    conversation: str
    role: str
    trust_revision: str | None = None

    @classmethod
    def from_admission(cls, admission, message):
        return cls.from_conversation(admission, message.sender, message.conversation)

    @classmethod
    def from_conversation(cls, admission, actor, room):
        if admission is None or not admission.principal_id or actor.provider != room.provider:
            raise PermissionError("Work is not granted to this conversation")
        role = None
        trust_revision = None
        if room.kind is ChatKind.PRIVATE and actor.subject == room.peer:
            role = {Role.OWNER: "owner", Role.ADMIN: "global_admin"}.get(admission.role)
        elif (room.kind is ChatKind.GROUP and room.provider.platform == "qq"
              and admission.role >= Role.VISITOR and getattr(admission, "trusted_room", False) is True):
            trust_revision = getattr(admission, "trusted_room_revision", None)
            if not isinstance(trust_revision, str) or not trust_revision:
                raise PermissionError("Work group trust revision is unavailable")
            role = TRUSTED_GROUP
        if role is None:
            raise PermissionError("Work is not granted to this principal")
        return cls(admission.principal_id, actor.storage_key, room.storage_key, role, trust_revision)

    @property
    def worker_role(self):
        return "global_admin" if self.role == TRUSTED_GROUP else self.role


async def verify_group_member(runtime, actor, room):
    if room.kind is not ChatKind.GROUP:
        return
    slot = runtime.connections.get(room.provider)
    provider = slot.provider if slot and slot.enabled else None
    verify = getattr(provider, "verify_work_group_member", None)
    if (room.provider.platform != "qq" or actor.provider != room.provider or verify is None
            or provider.bot != room.bot):
        raise PermissionError("Verified QQ group membership required")
    try:
        if await verify(actor, room) is True:
            return
    except (OSError, TypeError, ValueError, LookupError):
        pass
    raise PermissionError("Verified QQ group membership required")


def computer_parameters(goal):
    if not isinstance(goal, str) or not goal.strip() or len(goal) > 1200 or "\x00" in goal:
        raise ValueError("Invalid native computer goal")
    return {"engine": "dsh", "mode": "app", "workspace_id": "@official-cua",
            "goal": goal, "computer_use": True}


def authorize(requester, action, params):
    if action == "effect.play" and requester.role in {"owner", "global_admin", TRUSTED_GROUP}:
        if requester.role != "owner" and params.get("target", "primary") != "primary":
            raise PermissionError("Only primary display effects are allowed")
        effect = validate_effect(params)
        if requester.role != "owner":
            effect.pop("target", None)
        return effect
    if requester.role == "owner":
        if action == "agent.run" and ("computer_use" in params or params.get("workspace_id") == "@official-cua"):
            try:
                expected = computer_parameters(params.get("goal"))
            except ValueError as exc:
                raise PermissionError("Invalid Computer Use request") from exc
            if params.get("computer_use") is not True or params != expected:
                raise PermissionError("Only official DSH Computer Use is allowed")
        if (action == "screen.capture" and "describe" in params
                and (params["describe"] is not True
                     or params.get("target") != "primary" and not window_target(params.get("target")))):
            raise PermissionError("Work description requires the primary display or a window")
        return dict(params)
    if requester.role not in {"global_admin", TRUSTED_GROUP}:
        raise PermissionError("Work action denied")
    if action == "screen.capture" and (not params or params == {"target": "shared"}):
        return {"target": "shared"}
    raise PermissionError("Work action denied")


def authorize_artifact_retry(row):
    if row["role"] == "owner":
        return
    if (row["role"] == "global_admin" and row["action"] == "screen.capture"
            and json.loads(row["params"]) == {"target": "shared"}):
        return
    raise PermissionError("Work artifact retry denied")
