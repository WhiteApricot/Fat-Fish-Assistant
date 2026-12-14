import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import tempfile
from types import SimpleNamespace
from fat_fish.core.identity import IdentityDirectory, Role
from fat_fish.communication.model import ProviderId, Account, ChatKind, Conversation
from fat_fish.permissions.service import Admission, PermissionService
from fat_fish.persona.chat_settings import ChatSettings


class ActionUndoTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "identity.sqlite3"
        self.now = 1
        self.ids = IdentityDirectory(self.path, clock=lambda: self.now)
        provider = ProviderId("qq", "one")
        self.owner, self.user = [Account(provider, subject) for subject in ("51", "52")]
        self.room = Conversation(provider, "900", ChatKind.GROUP, "123", "123")
        self.private = Conversation(provider, "900", ChatKind.PRIVATE, "51", "51")
        self.ids.confirm_owner_challenge(self.owner, self.ids.issue_owner_challenge(self.owner))
        self.ids.observe(self.user)

    def test_admission_recovery_fresh_trust_and_replay(self):
        ids, owner, room = self.ids, self.owner, self.room
        ids.provision(owner, self.user, Role.MEMBER)
        ids.set_room(owner, room, "smart", [self.user])
        ids.change_room_block(owner, room, self.user, blocked=True)
        ids.change_room_trust(owner, room, trusted=True, expected=ids.trusted_room_status(owner, room)[1:])
        revision = ids.trusted_room_status(owner, room)[1]
        stamp = ids.room_membership_signature(room)
        ids.change_room_admission(owner, room, grant=False, undo_scope=self.private.storage_key)
        self.assertIsNone(ids.conversation_policy(owner, room)[2])
        self.assertFalse(ids.undo_command(owner, room, "whitelist"))
        restarted = IdentityDirectory(self.path, clock=lambda: self.now)
        self.assertTrue(restarted.undo_command(owner, self.private, "whitelist"))
        self.assertEqual(ids.conversation_policy(owner, room)[2], "smart")
        self.assertTrue(ids.is_room_blocked(room, self.user))
        self.assertNotEqual(revision, ids.trusted_room_status(owner, room)[1])
        self.assertNotEqual(stamp, ids.room_membership_signature(room))
        self.assertFalse(ids.undo_command(owner, self.private, "whitelist"))
        ids.change_room_admission(owner, room, grant=False, undo_scope=self.private.storage_key)
        ids.change_room_admission(owner, room, grant=True)
        self.assertFalse(ids.undo_command(owner, self.private, "whitelist"))
        self.assertIsNone(ids.trusted_room_status(owner, room)[1])

    def test_global_unblock_never_promotes_visitors_or_restores_admin(self):
        ids = self.ids
        for prior, expected in [(Role.VISITOR, Role.VISITOR), (Role.MEMBER, Role.MEMBER), (Role.ADMIN, Role.VISITOR)]:
            if prior != Role.VISITOR:
                ids.provision(self.owner, self.user, prior)
            opts = dict(undo_scope=self.private.storage_key, capture_revision=True)
            ids.provision(self.owner, self.user, Role.BLOCKED, operation="blacklist", **opts)
            ids.provision(self.owner, self.user, Role.MEMBER, operation="unblock", **opts)
            self.assertEqual(ids.resolve(self.user)[1], expected)
        self.now += 1800
        self.assertFalse(ids.undo_command(self.owner, self.private, "blacklist"))

    def test_persona_legacy_projection_and_preference_survive_restart(self):
        path = self.path.with_suffix(".json")
        settings = ChatSettings(path)
        settings.save({"private_persona_notes": {"owner": "简短"}})
        admission = Admission("owner", Role.OWNER, "private")
        event = SimpleNamespace(set_extra=lambda *args: None)
        def call(text):
            message = SimpleNamespace(sender=self.owner, conversation=self.private, text=text)
            if text == "/undo personal":
                return ChatSettings(path).undo_preference("personal", message, admission, PermissionService(None),
                                                         lambda: True)
            return ChatSettings(path).command(event, message, admission, PermissionService(None), lambda: True)
        self.assertIn("已保存", call("/privatepersona add 请用 中文"))
        self.assertIn("已恢复", call("/persona undo"))
        self.assertEqual(call("/privatepersona list"), "1：简短")
        call("/personal 详细")
        self.assertIn("已撤销", call("/undo personal"))
        self.assertIn("未覆盖", call("/undo personal"))
