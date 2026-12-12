"""Authorization for canonical communication events and deliveries."""
from dataclasses import dataclass

from fat_fish.core.identity import Role


@dataclass(frozen=True)
class Admission:
    principal_id: str
    role: int
    mode: str
    room_moderator: bool = False
    trusted_room: bool = False
    trusted_room_revision: str | None = None


class PermissionService:
    def __init__(self, directory):
        self.directory = directory

    def conversation(self, account, room, *, mentions=None):
        _, role, mode, principal_id, room_moderator, trust_revision = self.directory.conversation_policy(account, room)
        if not principal_id or not mode:
            return None
        if mentions is not None and mode == "mention" and room.bot not in mentions:
            return None
        return Admission(principal_id, role, mode, room_moderator, trust_revision is not None, trust_revision)

    @staticmethod
    def is_global_admin(admission):
        return admission.role >= Role.ADMIN

    @staticmethod
    def can_moderate(admission):
        return admission.room_moderator

    @staticmethod
    def can_manage_group_settings(admission):
        return admission.room_moderator or admission.trusted_room
