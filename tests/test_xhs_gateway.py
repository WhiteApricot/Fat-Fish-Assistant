import asyncio
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from fat_fish.communication.model import ChatKind
from fat_fish.core.identity import Role
from fat_fish.external_platform.xhs_auth import Session, Unavailable, save_private
from fat_fish.external_platform.xhs_client import XhsClient
from fat_fish.external_platform.xhs_notes import Target, resolve, verified_card, public_match
from fat_fish.gateway.platform_gateway import PlatformGateway
from fat_fish.gateway.xhs_read import Pages, deep

NOTE = "a"*24
BOT = "b"*24


def raw():
    return {"items": [{"id": NOTE, "note_card": dict(title="天坛", desc="木构", image_list=[],
                                                     user={"user_id": BOT})}]}


class NoteTests(unittest.TestCase):
    def test_link_origin_at_each_step(self):
        dest = f"https://www.xiaohongshu.com/discovery/item/{NOTE}?xsec_token=secret"
        target = resolve("题目 https://xhslink.com/o/123 测试", lambda url: dest)
        self.assertEqual(target.note, NOTE)
        self.assertNotIn("secret", target.canonical)
        for invalid in ["http://127.0.0.1/", "https://xhslink.com@evil.com/a",
                        "https://xhslink.com.evil.com/a", "https://xhslink.com/a"]:
            with self.assertRaises((ValueError, Unavailable)):
                resolve("https://xhslink.com/a", lambda url: invalid)
        with self.assertRaises(ValueError):
            resolve(dest + " " + dest, None)

    def test_proof_is_per_note_author_and_version(self):
        card = verified_card(raw(), Target(NOTE))
        self.assertFalse(card["public_verified"])
        snapshot = dict(noteId=NOTE, user=dict(userId=BOT), title="天坛", desc="木构")
        self.assertTrue(public_match(card, snapshot))
        for change in (dict(noteId=BOT), dict(user={}), dict(title="别的"), dict(desc="")):
            self.assertFalse(public_match(card, {**snapshot, **change}))
        with self.assertRaises(Unavailable):
            verified_card(raw(), Target(BOT))


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.gateway = PlatformGateway(private=tmp.name)
        self.msg = NS(conversation=NS(kind=ChatKind.PRIVATE, storage_key="room"),
                      text="/xhs status", event_id="event")
        self.admission = NS(role=Role.OWNER, principal_id="owner")
        self.runtime = NS(authorize=lambda m: self.admission)
        self.root = self.gateway.xhs.root

    async def command(self, args):
        self.msg.text = "/xhs " + args
        return await self.gateway.commands.find("xhs").handle(
            self.runtime, self.msg, self.admission, self.msg.text.split(), NS())

    async def test_owner_and_shutdown(self):
        self.msg.conversation.kind = ChatKind.GROUP
        self.assertIn("私聊", await self.command("enable"))
        self.assertFalse(self.root.exists())
        self.msg.conversation.kind = ChatKind.PRIVATE
        self.admission.role = Role.ADMIN
        self.assertIn("主人", await self.command("disable"))
        self.admission.role = Role.OWNER
        self.assertIn("停用", await self.command("disable"))
        self.assertIn("停用", await self.command("read " + NOTE))
        self.assertIn("启用", await self.command("enable"))
        self.assertIn("未绑定", await self.command("read " + NOTE))
        self.assertFalse(Session(self.root).path.exists())

    def bind(self):
        save_private(Session(self.root).path, ('{"account":"'+BOT+'","cookies":{}}').encode())

    async def test_read_and_privacy(self):
        self.bind()
        with patch.object(XhsClient, "request", new=AsyncMock(side_effect=[raw(), {}])):
            reply = await self.command("read " + NOTE)
        self.assertIn("木构", reply)
        self.assertNotIn("cookies", reply)
        self.assertIn("未核实", reply)
        with patch.object(XhsClient, "request", new=AsyncMock(side_effect=[raw(), {}])):
            self.assertIn("未送模型", await self.command("deep " + NOTE))

    async def test_task_aliases_and_maintenance_allowlist(self):
        self.bind()
        self.assertIn("暂无", await self.command("task list"))
        self.assertIn("无对应", await self.command("task reconcile unknown"))
        with patch("fat_fish.gateway.xhs_maintenance._manage", return_value="ok") as manage:
            self.assertIn("停用", await self.command("runtime update"))
            await self.command("disable")
            await self.command("runtime upgrade --source other")
            manage.assert_not_called()
            self.assertIn("已完成", await self.command("runtime update"))
            manage.assert_called_once_with(self.root, "upgrade")

    async def test_verification_halts_unattended_requests(self):
        self.bind()
        client = XhsClient(self.root, AsyncMock(return_value=True))
        with patch("fat_fish.external_platform.xhs_client.interpreter", return_value=Session(self.root).path), \
                patch("subprocess.run", return_value=NS(stdout=b'{"error":"NeedVerifyError"}')) as worker:
            for _ in range(2):
                with self.assertRaises(Unavailable):
                    await client.feed()
            worker.assert_called_once()
            worker.return_value.stdout = b'{"result": true}'
            await client.request("verify")
            self.assertFalse((self.root / "verification-required").exists())

    async def test_scoped_pages_and_revocation(self):
        self.bind()
        client = XhsClient(self.root, AsyncMock(return_value=True))
        pages = Pages(client, self.msg, "owner")
        with patch.object(client, "search", new=AsyncMock(return_value=[(Target(NOTE), "天坛")])):
            key = (await pages.render("search", "天坛")).split()[-1]
        self.assertEqual(pages.load(key), ["search", "天坛", "2", [NOTE]])
        with patch.object(client, "search", new=AsyncMock(return_value=[(Target(NOTE), "天坛")])):
            self.assertNotIn(NOTE, await pages.render(*pages.load(key)))
        with self.assertRaises(Unavailable):
            Pages(client, self.msg, "other").load(key)
        await self.command("disable")
        with self.assertRaises(PermissionError):
            await client.call("get_home_feed")

    async def test_optional_memory_does_not_require_association(self):
        bridge = NS(related_readings=AsyncMock(return_value=()), xhs_read_completed=AsyncMock())
        card = dict(verified_card(raw(), Target(NOTE)), public_verified=True)
        with patch("fat_fish.gateway.xhs_read.request_public_text", new=AsyncMock(return_value="建筑说明")) as model:
            text = await deep(NS(context=None, memory_bridge=bridge), None, self.msg, "p", card, lambda: True)
        self.assertIn("建筑说明", text)
        self.assertNotIn("可选的历史公开材料", model.await_args.args[2])
        self.assertEqual(bridge.xhs_read_completed.await_args.args[5], "木构")

    async def test_private_image_url_not_used_even_if_public_text_matches(self):
        card = dict(verified_card(raw(), Target(NOTE)), public_verified=True,
                    image_list=[{"url": "https://a.xhscdn.com/account-only"}])
        with patch("fat_fish.gateway.xhs_read.image_bytes") as fetch:
            answer = await deep(self.gateway, None, self.msg, "p", card, lambda: True, 1)
        fetch.assert_not_called()
        self.assertIn("缺少公开原图", answer)

    async def test_login_cancel_during_poll_does_not_persist_account(self):
        import time
        owner = NS(allowed=True)
        def poll(*args):
            owner.allowed = False
            return {"state": {"account": BOT}, "challenge": {}}
        with patch("fat_fish.external_platform.xhs_client._request", side_effect=poll), \
                patch("fat_fish.gateway.xhs_commands.asyncio.sleep", new=AsyncMock()):
            await self.gateway.xhs._poll({"expires": time.monotonic()+30}, lambda: owner.allowed)
        self.assertFalse(Session(self.root).path.exists())

    async def test_activation_failure_survives_restart(self):
        with patch("fat_fish.external_platform.xhs_client.interpreter", return_value=Path(__file__)), \
                patch("subprocess.run", return_value=NS(stdout=b'{"error":"NeedVerifyError","stage":"activate"}')):
            self.assertIn("未创建登录码", await self.command("account login"))
        self.gateway = PlatformGateway(private=self.root.parent)
        self.assertIn("未创建登录码", await self.command("status"))
        self.assertFalse(Session(self.root).path.exists())

    async def test_cancel_drains_worker_before_unlocking(self):
        self.bind()
        client = XhsClient(self.root, AsyncMock(return_value=True))
        started = asyncio.Event()
        loop = asyncio.get_running_loop()
        release = threading.Event()

        def worker(*args):
            loop.call_soon_threadsafe(started.set)
            release.wait(5)

        with patch("fat_fish.external_platform.xhs_client._request", side_effect=worker):
            task = asyncio.create_task(client.request("verify"))
            try:
                await asyncio.wait_for(started.wait(), 2)
                task.cancel()
                await asyncio.sleep(0)
                self.assertTrue(client.lock.locked())
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertFalse(client.lock.locked())
