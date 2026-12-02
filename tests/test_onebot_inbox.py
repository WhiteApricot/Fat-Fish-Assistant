import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock


SOURCE = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SOURCE))

from fat_fish.communication.model import ProviderId
from fat_fish.communication.onebot_inbox import InboxAdmission, OneBotInbox
from fat_fish.gateway.platform_gateway import PlatformGateway


class OneBotInboxTests(unittest.IsolatedAsyncioTestCase):
    async def test_process_exit_leaves_original_event_and_order(self):
        with tempfile.TemporaryDirectory() as directory:
            env = dict(os.environ, PYTHONPATH=str(SOURCE))
            subprocess.run(
                [sys.executable, "-B", "-c", """
import os
import sys
from fat_fish.communication.onebot_inbox import InboxAdmission, OneBotInbox

inbox = OneBotInbox(sys.argv[1], capacity=2)
assert inbox.store("chat", "900", "42", {"time": 500, "message": [{"type": "text", "data": {"text": "测试"}}]}) is InboxAdmission.STORED
assert inbox.store("chat", "900", "43", {"user_id": 32}) is InboxAdmission.STORED
inbox.mark_mutation("chat", "900", "42")
assert inbox.store("chat", "900", "42", {}) is InboxAdmission.DUPLICATE
assert inbox.store("chat", "900", "44", {}) is InboxAdmission.FULL
os._exit(0)
""", directory], env=env, check=True, timeout=30,
            )
            inbox = OneBotInbox(directory, capacity=2, max_event_bytes=200)
            rows = inbox.pending("chat", "900")
            self.assertEqual([row[0] for row in rows], ["42", "43"])
            self.assertEqual(rows[0][1]["message"][0]["data"]["text"], "测试")
            self.assertEqual(inbox.pending("chat", "another-bot"), [])
            self.assertTrue(inbox.mutation_started("chat", "900", "42"))
            self.assertFalse(inbox.mutation_started("chat", "900", "43"))
            self.assertIs(inbox.store("chat", "900", "45", {"message": "x" * 201}), InboxAdmission.OVERSIZE)
            inbox.finish("chat", "900", "42")
            self.assertFalse(inbox.mutation_started("chat", "900", "42"))
            self.assertIs(inbox.store("chat", "900", "44", {}), InboxAdmission.STORED)

    async def test_native_dispatch_persists_before_conversion_and_releases_after_pipeline(self):
        with tempfile.TemporaryDirectory() as directory:
            gateway = PlatformGateway(private=directory)
            gateway.registry.configured = Mock(return_value={ProviderId("qq", "chat"): (None, "900")})
            payload = {"self_id": 900, "message_type": "private", "user_id": 32, "message_id": 42}
            extras = {}
            event = SimpleNamespace(set_extra=extras.__setitem__, get_extra=extras.get)

            async def convert_message(native):
                extras["conversion_started"] = time.monotonic()
                self.assertEqual(gateway._onebot_inbox.pending("chat", "900")[0][1], native)
                return native

            adapter = SimpleNamespace(metadata=SimpleNamespace(id="chat"),
                                      convert_message=convert_message, create_event=Mock(return_value=event),
                                      commit_event=Mock())
            await gateway.queue_onebot(adapter, payload)
            await gateway.queue_onebot(adapter, payload)
            adapter.commit_event.assert_called_once_with(event)
            self.assertLessEqual(extras["_ffa_ingress_monotonic"], extras["conversion_started"])
            gateway._run_event = AsyncMock(side_effect=ConnectionError)
            with self.assertRaises(ConnectionError):
                await gateway.run(event, None)
            self.assertEqual(len(gateway._onebot_inbox.pending("chat", "900")), 1)
            gateway._run_event = AsyncMock(return_value=None)
            await gateway.run(event, None)
            self.assertEqual(gateway._onebot_inbox.pending("chat", "900"), [])

    async def test_replay_with_submitted_reply_does_not_enter_model_pipeline(self):
        with tempfile.TemporaryDirectory() as directory:
            gateway = PlatformGateway(private=directory)
            address = ProviderId("qq", "chat")
            message = SimpleNamespace(event_id="event", conversation=SimpleNamespace(
                provider=address, bot="900", storage_key="conversation",
            ))
            runtime = gateway.communication()
            runtime.connections[address] = SimpleNamespace(enabled=True, state="healthy", provider=SimpleNamespace(bot="900"))
            self.assertTrue(runtime.seen.begin_delivery("ingress", "event"))
            self.assertTrue(runtime.seen.begin_delivery("reply:conversation", "event:1"))
            self.assertTrue(runtime.seen.finish_delivery("reply:conversation", "event:1", "submitted", receipt="123"))
            token = ("chat", "900", "stored")
            gateway._onebot_inbox.store(*token, {})
            extras = {"_ffa_inbox_token": token, "_ffa_inbox_replay": True}
            event = SimpleNamespace(get_extra=extras.get, set_extra=extras.__setitem__, stop_event=Mock())
            downstream = AsyncMock()
            await gateway._run(event, downstream, message, 0, None)
            downstream.assert_not_awaited()
            event.stop_event.assert_called_once()
            self.assertEqual(runtime.seen.delivery("ingress", "event"), "completed")
