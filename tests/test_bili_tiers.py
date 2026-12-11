from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from fat_fish.communication.model import Account, ProviderId
from fat_fish.core.identity import IdentityDirectory, Role
from fat_fish.external_platform.bili_access import BiliAccessStore, BiliRole, resolve_bili_identity
from fat_fish.external_platform.bili_reply_candidates import mention_actor_allowed, mention_admission_rejection
from fat_fish.external_platform.interaction_settings import InteractionSettings
from fat_fish.tasks.store import TaskStore


class BilibiliTierTests(unittest.TestCase):
    def test_roles_use_verified_chat_linkage_and_only_outbound_follow_direction(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)
            directory = IdentityDirectory(path / "identity.db")
            provider = ProviderId("bilibili", "inbox")
            qq = ProviderId("qq", "chat")
            owner = Account(qq, "owner")
            token = directory.issue_owner_challenge(owner)
            owner_id = directory.confirm_owner_challenge(owner, token)
            directory.confirm_platform_link(Account(provider, "51"), directory.issue_platform_link(owner))
            member = Account(qq, "member")
            directory.observe(member)
            directory.provision(owner, member, Role.MEMBER)
            directory.confirm_platform_link(Account(provider, "52"), directory.issue_platform_link(member))
            runtime = SimpleNamespace(identities=directory)
            clock = [100]
            access = BiliAccessStore(path / "policy.db", "42", clock=lambda: clock[0])
            for peer, expected in (("51", BiliRole.OWNER), ("52", BiliRole.ASSISTANT_USER),
                                   ("53", BiliRole.STRANGER)):
                identity = resolve_bili_identity(runtime, "42", peer, authenticated=True, provider=provider)
                self.assertEqual(identity.role, expected)
                self.assertEqual(access.resolve(peer, authenticated=True, identity=identity)["role"], expected)
            self.assertEqual(resolve_bili_identity(runtime, "42", "51", authenticated=True).principal, owner_id)
            revision = access.change("53", "grant-dm", authorize_owner=lambda: True)
            self.assertIsNone(access.dm_state("53"))
            self.assertTrue(access.observe_relationship("53", authenticated_bot="42", bot_follows=False,
                                                        peer_follows=True, revision=revision))
            self.assertEqual(access.resolve("53", authenticated=True)["role"], BiliRole.STRANGER)
            self.assertTrue(access.observe_relationship("53", authenticated_bot="42", bot_follows=True,
                                                        peer_follows=False, revision=access.revision("53")))
            self.assertEqual(access.resolve("53", authenticated=True)["role"], BiliRole.ASSISTANT_USER)
            clock[0] += 121
            self.assertEqual(access.resolve("53", authenticated=True)["role"], BiliRole.STRANGER)
            self.assertIsNone(access.dm_state("53"))
            directory.unlink(owner, Account(provider, "52"))
            self.assertTrue(resolve_bili_identity(runtime, "42", "52", authenticated=True).blocked)

    def test_unknown_public_mention_can_get_ordinary_reply_without_requesting_content(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "policy.db"
            proof = {"candidate": {"trigger": "verified_mention", "truncated": False, "text": "有点好笑"},
                     "notice": {"author": "51"}}
            runtime = SimpleNamespace()
            self.assertIsNone(mention_admission_rejection(runtime, path, "42", proof))
            self.assertFalse(mention_actor_allowed(runtime, path, "42", proof))
            access = BiliAccessStore(path, "42")
            access.change("51", "revoke", authorize_owner=lambda: True)
            self.assertEqual(mention_admission_rejection(runtime, path, "42", proof), "reply_not_authorized")

    def test_reply_allowances_default_migrate_and_serialize_separately(self):
        import sqlite3

        with TemporaryDirectory() as folder:
            path = Path(folder) / "settings.db"
            with closing(sqlite3.connect(path)) as old, old:
                old.execute("CREATE TABLE interaction_replies(id INTEGER PRIMARY KEY, quota INTEGER, authors TEXT)")
                old.execute("INSERT INTO interaction_replies VALUES (1, 8, '[]')")
            limits = InteractionSettings(path)
            values = limits.replies()
            self.assertEqual((values["stranger_replies_per_7d"], values["assistant_user_replies_per_7d"]), (8, 100))
            limits.replies(stranger_limit=3, assistant_user_limit=12, authors=["42"], authorize=lambda: True)
            values = limits.replies(limit=4, authors=["42"], authorize=lambda: True)
            self.assertEqual((values["stranger_replies_per_7d"], values["assistant_user_replies_per_7d"]), (4, 12))
            values = limits.replies(stranger_limit=101, assistant_user_limit=250, authorize=lambda: True)
            self.assertEqual(values["stranger_replies_per_7d"], 101)
            self.assertEqual(limits.replies()["assistant_user_replies_per_7d"], 250)
            with self.assertRaises(ValueError):
                limits.replies(assistant_user_limit=1 << 53, authorize=lambda: True)
            defaults = InteractionSettings(Path(folder) / "fresh.db").replies()
            self.assertEqual((defaults["stranger_replies_per_7d"], defaults["assistant_user_replies_per_7d"]), (3, 100))

    def test_actual_public_poll_is_fenced_for_five_minutes_across_tasks(self):
        with TemporaryDirectory() as folder:
            clock = [1000]
            path = Path(folder) / "reads.db"
            first = TaskStore(path, clock=lambda: clock[0])
            first.submit("fixture", "first", {}, priority=3, expires=2000)
            lease = first.claim(30)
            self.assertEqual(first.account_reply_poll_delay(lease, "42"), 0)
            first.finish(lease, state="succeeded", document={})
            late = TaskStore(path, clock=lambda: clock[0])
            late.submit("fixture", "second", {}, priority=3, expires=2000)
            clock[0] = 1100
            lease = late.claim(30)
            self.assertEqual(late.account_reply_poll_delay(lease, "42"), 200)
            late.finish(lease, state="queued", document={}, delay=200)
            clock[0] = 1300
            self.assertEqual(late.account_reply_poll_delay(late.claim(30), "42"), 0)
