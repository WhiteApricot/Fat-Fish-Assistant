import asyncio
import json
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

from fat_fish.external_platform.dsh_bili_settings import BiliSettingsMailbox, SettingsRequest
from fat_fish.gateway.desktop_settings import desktop_local_setting
from fat_fish.memory.runtime import ContentCard, Scope, SourceEvent
from fat_fish.persona.chat_settings import LockedSetting
from test_memory_page_contract import PageFixture


class DesktopMemoryTests(PageFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.gateway = SimpleNamespace(memory_bridge=self.bridge)
        self.bridge.dashboard_scope = lambda: (self.scope, "verified")
        self.communication = SimpleNamespace(identities=SimpleNamespace(
            owner_account=lambda: "owner", principal_id=lambda account: self.scope.owner))
        self.reader = Scope("tenant", "bot", "private", "reader")
        self.bridge.reading_scopes = lambda origin: (self.reader,)

    def request(self, action, *values):
        return SettingsRequest.parse(dict(id=uuid4().hex, section="memory", action=action,
                                          values=list(values), created_at=time.time()))

    async def run_action(self, action, *values):
        return await desktop_local_setting(self.gateway, self.communication, self.request(action, *values),
                                           "owner", self.scope.owner, None)

    async def test_search_and_correction_pin_the_revision(self):
        result = await self.call("memories/create", text="我喜欢咖啡")
        await self.wait_for_commit(result["operation"])
        found = await self.run_action("search", "咖啡")
        self.assertIn("我喜欢咖啡", found)
        handle = found.split(" · ")[0]
        self.assertRegex(handle, "^[0-9a-f]{24}$")
        self.assertIn("已暂停", await self.run_action("off"))
        self.assertIsInstance(await self.run_action("search", "咖啡"), LockedSetting)
        self.assertIn("已开启", await self.run_action("on"))
        self.assertIsInstance(await self.run_action("update", handle, "我喜欢茶"), LockedSetting)
        new_handle = (await self.run_action("search", "咖啡")).split(" · ")[0]
        self.assertNotEqual(handle, new_handle)
        self.assertIsInstance(await self.run_action("update", new_handle, "听说他喜欢茶"), LockedSetting)
        self.assertIn("交给后台", await self.run_action("update", new_handle, "我喜欢茶"))
        for _ in range(100):
            if "我喜欢茶" in await self.run_action("search", "喜欢茶"):
                break
            await asyncio.sleep(.03)
        else:
            self.fail("Correction was not published")
        self.assertNotIn("咖啡", await self.run_action("search", "咖啡"))

    async def test_cards_hide_excerpts_and_other_scopes(self):
        for target in (self.reader, Scope("tenant", "bot", "private", "unrelated")):
            title = "文章 " + target.owner
            url = "https://example.org/" + target.owner
            event = SourceEvent(title, target, title, target.owner, role="confirmed", source_kind="content_read",
                                source_ref=url, delivery_ref=title, authorization_ref="verified",
                                card=ContentCard(title, title, url, excerpts=("hidden",)))
            self.assertEqual(await self.runtime.submit(event), "accepted")
        for _ in range(100):
            with self.runtime._db() as db:
                if db.execute("SELECT count(*) FROM publication WHERE visible=1").fetchone()[0] == 2:
                    break
            await asyncio.sleep(.03)
        else:
            self.fail("Card fixtures not published")
        rows = await self.run_action("cards", "文章")
        self.assertIn("example.org", rows)
        self.assertIn("reader", rows)
        self.assertNotIn("hidden", rows)
        self.assertNotIn("unrelated", rows)
        self.assertNotIn("文章", await self.run_action("search", "文章"))
        self.allowed = False
        self.assertNotIn("reader", await self.run_action("cards", "文章"))

    async def test_owner_change_or_unavailable_runtime_denied(self):
        self.assertIn("已开启", await self.run_action("status"))
        self.communication.identities.owner_account = Mock(side_effect=["owner", "other"])
        self.assertIsInstance(await self.run_action("search", "keyword"), LockedSetting)
        self.communication.identities.owner_account = lambda: "other"
        self.assertIsInstance(await self.run_action("off"), LockedSetting)
        self.assertTrue(await self.runtime.enabled(self.scope))
        self.bridge.runtime = None
        self.assertIsInstance(await self.run_action("status"), LockedSetting)

    async def test_memory_receipt_marked_and_no_destructive_actions(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            mailbox = BiliSettingsMailbox(directory)
            mailbox.finish(self.request("search", "keyword"), True, "private")
            result = json.loads((directory / "result.json").read_text("utf8"))
            self.assertEqual(result["section"], "memory")
        for action in ("reset", "delete", "remember", "panel"):
            with self.assertRaises(ValueError):
                self.request(action)
