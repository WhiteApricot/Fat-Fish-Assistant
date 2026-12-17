import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from fat_fish.external_platform.dsh_bili_settings import BiliSettingsMailbox, SettingsRequest


class DesktopSettingsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / "ffa-dsh-bili-settings"
        self.root.mkdir(mode=0o700)
        self.box = BiliSettingsMailbox(self.root)

    def request(self, section, action, values):
        data = {"id": "a" * 32, "section": section, "action": action, "values": values, "created_at": time.time()}
        self.box.request.write_text(json.dumps(data), encoding="utf-8")
        return data

    def test_routes_only_settings_to_core_commands(self):
        self.request("recommend", "at", ["Asia/Taipei", "21:00", "2026-12-09T00:00:00+08:00", "bilibili_dm"])
        request = self.box.claim()
        self.assertEqual(request.command, ("recommend", "at", "21:00", "bili_dm", "tz=Asia/Taipei",
                                           "until=2026-12-09T00:00:00+08:00"))
        self.box.finish(request, True, "设置已更新")
        self.assertEqual(json.loads((self.root / "result.json").read_bytes())["id"], "a" * 32)
        self.assertFalse(self.box.processing.exists())
        for forbidden in (("publish", "send", []), ("access", "grant-dm", ["x"]), ("mine", "add", ["a\n/send"]), ("reply-watch", "off", [])):
            with self.subTest(forbidden=forbidden), self.assertRaises(ValueError):
                SettingsRequest.parse(self.request(*forbidden))

    def test_panel_allowlist_matches_core_and_limits_private_preferences(self):
        from fat_fish.external_platform.dsh_bili_settings import _SECTIONS
        actions = Path(__file__).resolve().parents[1] / "panel" / "actions.json"
        self.assertEqual(json.loads(actions.read_bytes()), json.loads(json.dumps(_SECTIONS)))
        for action, values in (("personal", ["extra"]), ("personal", ["标准", "other"]),
                               ("owner-sources-off", ["other"]), ("owner-web-on", ["global"]),
                               ("owner-commands-off", ["other"])):
            with self.subTest(action=action, values=values), self.assertRaises(ValueError):
                SettingsRequest.parse(self.request("chat", action, values))

    def test_browser_dates_are_interpreted_in_selected_zone(self):
        data = self.request("recommend", "at", ["America/New_York", "21:00", "2027-01-02T18:30", "bilibili_dm"])
        self.assertEqual(SettingsRequest.parse(data).command[-1], "until=2027-01-02T18:30:00-05:00")
        data["values"][2] = "2027-03-14T02:30"
        with self.assertRaisesRegex(ValueError, "authorization time"):
            SettingsRequest.parse(data)

    def test_desktop_accepts_channel_and_quota_for_both_recommendation_modes(self):
        for mode, times, channel, quota in (
            ("on", ["00:00", "24:00"], "mention", "3"),
            ("at", ["21:00"], "dm", "2"),
        ):
            values = ["Asia/Taipei", *times, "permanent", f"bilibili_{channel}", quota]
            with self.subTest(mode=mode):
                request = SettingsRequest.parse(self.request("recommend", mode, values))
                self.assertEqual(request.command, ("recommend", mode, *times, f"bili_{channel}", quota,
                                                   "tz=Asia/Taipei", "until=permanent"))

    def test_desktop_values_preserve_schedule_modes_and_exclude_private_routing(self):
        from fat_fish.external_platform.dsh_bili_settings import desktop_values

        scope = {"room": "internal room", "sender": "internal sender", "starts": "08:20",
                 "stops": "09:55", "expires": 2000, "timezone": "Europe/Paris"}
        value = desktop_values(
            interests={"mine": {"enabled": False, "topics": {"漫画": {"source": "internal event"}}}},
            interaction=False, exploration={"enabled": True, "config": scope},
            recommendation={"config": {**scope, "at": "08:20", "channel": "bilibili_dm"}},
            daily={"enabled": True, "schedule": {**scope, "mode": "at"}, "expires": 2000, "timezone": "Europe/Paris"},
            now=1000,
        )
        self.assertEqual(value["mine"], {"enabled": False, "topics": ["漫画"]})
        self.assertEqual(value["schedule"]["stops"], "09:55")
        self.assertEqual(value["recommend"]["channel"], "bilibili_dm")
        self.assertEqual(value["recommend"]["quota"], 1)
        self.assertEqual(value["policy"]["mode"], "at")
        self.assertNotIn("reply-watch", value)
        self.assertNotIn("internal", json.dumps(value))

    def test_command_queued_for_an_offline_instance_expires_without_replay(self):
        data = self.request("interaction", "on", [])
        data["created_at"] -= 31
        self.box.request.write_text(json.dumps(data), encoding="utf-8")
        self.assertIsNone(self.box.claim())
        receipt = json.loads((self.root / "result.json").read_bytes())
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["id"], "a" * 32)
        self.assertIn("过期", receipt["message"])

    def test_uncertain_crash_claim_is_never_reexecuted(self):
        self.request("interaction", "off", [])
        self.assertIsNotNone(self.box.claim())
        self.assertTrue(self.box.processing.exists())
        self.assertIsNone(self.box.claim())
        self.assertFalse(self.box.processing.exists())
        self.assertIn("结果未知", json.loads((self.root / "result.json").read_bytes())["message"])

    def test_readonly_inventory_and_direct_messages_are_separate(self):
        status = {"recommend": "关闭"}
        features = {"私信": True}
        self.box.state(status, features)
        self.assertEqual(json.loads((self.root / "state.json").read_bytes()), {"status": status, "features": features})
        data = {"id": "a" * 32, "section": "access", "action": "grant-dm", "values": ["123"], "created_at": time.time()}
        with self.assertRaisesRegex(ValueError, "outside the supported scope"):
            SettingsRequest.parse(data)

class DesktopOwnerRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_enabled_all_day_schedule_returns_save_and_status_receipts(self):
        from types import SimpleNamespace
        from unittest.mock import Mock, patch

        from fat_fish.communication.model import ChatKind
        from fat_fish.core.identity import Role
        from fat_fish.external_platform.authorization_expiry import PERMANENT_EXPIRY
        from fat_fish.gateway.platform_gateway import PlatformGateway

        tasks = SimpleNamespace(exploration_configured=True, store=SimpleNamespace(clock=lambda: 100),
                                scheduler=SimpleNamespace(notify=Mock()),
                                configure_schedule=Mock(return_value={
            "revision": 1, "enabled": True, "latest": None,
            "config": {"starts": "00:00", "stops": "24:00", "timezone": "Asia/Taipei",
                       "expires": PERMANENT_EXPIRY, "quota": 2, "videos_per_run": 3},
        }))
        gateway = SimpleNamespace(_start_external_reads=lambda: tasks)
        message = SimpleNamespace(conversation=SimpleNamespace(kind=ChatKind.PRIVATE))
        admission = SimpleNamespace(principal_id="owner", role=Role.OWNER)
        save = ("on", "00:00", "24:00", "2", "tz=Asia/Taipei", "until=permanent")
        normalized = ("on", "Asia/Taipei", "00:00", "24:00", "permanent", "2")
        with patch.dict("os.environ", {"FFA_BILI_RUNTIME_DISABLED": "0"}):
            for args in (save, ()):
                result = await PlatformGateway._bili_command(gateway, None, message, admission,
                                                            ("/bili", "schedule", *args), None)
                self.assertIn("00:00–24:00", result)
                self.assertIn("永久有效", result)
                self.assertIn("每天最多探索 2 次，每次最多探索 3 个不同视频", result)
                tasks.configure_schedule.assert_called_with(message, "owner", normalized if args else ())
            result = await PlatformGateway._bili_command(gateway, None, message, admission,
                                                        ("/bili", "schedule", "owner", *save), None)
            self.assertIn("主人兴趣探索", result)
            tasks.configure_schedule.assert_called_with(message, "owner", normalized, kind="owner")
            self.assertEqual(tasks.scheduler.notify.call_count, 2)


    async def test_restore_unique_verified_qq_owner_before_any_message(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from fat_fish.communication.model import Account, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.gateway.platform_gateway import PlatformGateway

        private = Path(self.enterContext(TemporaryDirectory()))
        gateway = PlatformGateway(private=private)
        address = ProviderId("qq", "fixture")
        owner = Account(address, "555")
        admission = SimpleNamespace(principal_id="owner", role=Role.OWNER)
        refreshed = set()

        async def refresh(account, room, identities):
            self.assertEqual((account, room.peer, room.thread), (owner, "555", "555"))
            refreshed.add(room.storage_key)

        slot = SimpleNamespace(enabled=True, provider=SimpleNamespace(bot="333", refresh_delivery_access=refresh))
        runtime = SimpleNamespace(
            identities=SimpleNamespace(owner_account=lambda: owner, principal_id=lambda _: "owner",
                                       accounts_for=lambda *_: (owner,)),
            connections={address: slot}, ready_for_push=AsyncMock(return_value=True),
            authorize=lambda event: admission if event.conversation.storage_key in refreshed else None,
        )
        message, result = await gateway._settings_owner_source(runtime, "request-1")
        self.assertEqual((message.sender, result), (owner, admission))
        self.assertEqual(message.message_id, "request-1")
        runtime.identities.accounts_for = lambda *_: (owner, Account(address, "777"))
        self.assertIsNone(await gateway._settings_owner_source(runtime, "request-2"))


class DesktopPlatformSelectionTests(unittest.TestCase):
    def test_env_only_bilibili_uses_the_same_selection_in_health_and_worker(self):
        from fat_fish_management.desktop_platforms import read_selection, save_selection, startup_environment

        root = Path(self.enterContext(TemporaryDirectory()))
        (root / "data").mkdir()
        (root / "private").mkdir()
        (root / "data/cmd_config.json").write_text(json.dumps({"platform": [
            {"type": "aiocqhttp", "enable": False}, {"type": "lark", "enable": True},
        ]}))
        inherited = {"FFA_BILI_WHALE_CLI": "fixture", "FFA_BILI_ENABLE_PRIVATE_CHAT": "1",
                     "FFA_DSH_BILI_TEST": "inherited"}
        native, persisted, selected = read_selection(root, inherited)
        self.assertEqual(persisted, {})
        self.assertEqual(selected["enabled"], ["lark", "bilibili"])
        effective = dict(inherited)
        startup_environment(root, effective)
        self.assertEqual(effective["FFA_DESKTOP_PLATFORM_SELECTION"], "lark,bilibili")

        save_selection(root, native, persisted, ["lark"], selected["configured"])
        _, persisted, selected = read_selection(root, inherited)
        self.assertEqual(persisted, {"FFA_BILI_RUNTIME_DISABLED": "1"})
        self.assertEqual(selected["enabled"], ["lark"])
        effective = {**inherited, "FFA_BILI_RUNTIME_DISABLED": "0"}
        startup_environment(root, effective)
        self.assertEqual(effective["FFA_DESKTOP_PLATFORM_SELECTION"], "lark")
        self.assertEqual(effective["FFA_BILI_ENABLE_PRIVATE_CHAT"], "0")

    def test_selection_does_not_remove_adapters_or_other_policy(self):
        from itertools import combinations
        from fat_fish_management.desktop_controls import runtime_environment
        from fat_fish_management.desktop_platforms import read_selection, save_selection

        home = Path(self.enterContext(TemporaryDirectory()))
        (home / "data").mkdir()
        (home / "private").mkdir()
        config = {"platform": [
            {"type": "aiocqhttp", "enable": True, "existing": "kept"},
            {"type": "lark", "enable": True},
            {"type": "other", "enable": True},
        ]}
        (home / "data/cmd_config.json").write_text(json.dumps(config), encoding="utf-8")
        (home / "private/ffa-bilibili-runtime.json").write_text(json.dumps({
            "FFA_BILI_WHALE_CLI": "fixture", "FFA_BILI_ENABLE_PRIVATE_CHAT": "1",
        }), encoding="utf-8")

        all_platforms = ("qq", "lark", "bilibili")
        for count in range(4):
            for desired in combinations(all_platforms, count):
                with self.subTest(desired=desired):
                    native, env, status = read_selection(home)
                    save_selection(home, native, env, desired, status["configured"])
                    updated, _, selection = read_selection(home)
                    self.assertEqual(selection["enabled"], list(desired))
                    self.assertEqual(updated["platform"][0]["existing"], "kept")
                    self.assertTrue(updated["platform"][2]["enable"])
                    loaded = {}
                    runtime_environment(home, loaded)
                    self.assertEqual(loaded["FFA_BILI_ENABLE_PRIVATE_CHAT"],
                                     "1" if "bilibili" in desired else "0")

    @unittest.skipUnless(__import__("os").name == "nt", "Windows launcher")
    def test_background_snowluma_keeps_official_entry_and_no_console(self):
        import subprocess
        from unittest.mock import patch
        from fat_fish_management import windows

        root = Path(self.enterContext(TemporaryDirectory()))
        with patch("subprocess.Popen") as launch:
            windows.launch_snowluma(root, "launcher.bat", 5099, background_log=root / "launcher.log")
        args, options = launch.call_args
        self.assertEqual(args[0][1:], ["/d", "/c", "launcher.bat"])
        self.assertEqual(options["creationflags"], subprocess.CREATE_NO_WINDOW)
        self.assertEqual(options["stdin"], subprocess.DEVNULL)
        self.assertEqual(options["stderr"], subprocess.STDOUT)



class ExternalActivityPolicyTests(unittest.TestCase):
    def test_slots_keep_separate_windows_and_accept_full_day(self):
        from datetime import datetime, timezone
        from fat_fish.tasks.activity_window import due_slot, validate_window

        validate_window("00:00", "24:00")
        slots = set()
        for minute in range(1440):
            local = datetime(2026, 12, 8, minute // 60, minute % 60, tzinfo=timezone.utc)
            slot = due_slot("42", local, "00:00", "24:00", 3, local.timestamp())
            if slot:
                slots.add(slot[0])
        self.assertEqual(slots, {0, 1, 2})

    def test_persisted_slot_and_source_deduplication(self):
        from fat_fish.tasks.store import TaskStore

        root = Path(self.enterContext(TemporaryDirectory()))
        store = TaskStore(root / "tasks.db", clock=lambda: 100)
        revision = store.save_plan("42", {"quota": 2}, authorize=lambda: True)
        self.assertTrue(store.admit_exploration_day("42", revision, "2026-12-08", "owner", {}, 200, slot=0))
        self.assertFalse(store.admit_exploration_day("42", revision, "2026-12-08", "owner", {}, 200, slot=0))
        self.assertTrue(store.admit_exploration_day("42", revision, "2026-12-08", "owner", {}, 200, slot=1))
        self.assertFalse(store.admit_exploration_day("42", revision, "2026-12-08", "owner", {}, 200, slot=2))
        url = "https://www.bilibili.com/video/BV11TCgz8EFb"
        first = store.submit("owner", "first", {}, priority=1, expires=200)
        self.assertTrue(store.reserve_exploration_source("42", url, first))
        self.assertTrue(store.reserve_exploration_source("42", url, first))
        self.assertFalse(store.reserve_exploration_source("42", url, "second"))
        self.assertIn("BV11TCgz8EFb", store.completed_exploration_videos("42"))

    def test_recognizes_only_valid_structured_bilibili_card_link(self):
        from fat_fish.integrations.qq_bili_card import card_link

        def raw(detail):
            return {"message": [{"type": "json", "data": {"data": json.dumps({"meta": {"detail_1": detail}})}}]}

        self.assertEqual(card_link(raw({"qqdocurl": "https://b23.tv/Abc12?share=1"})), "https://b23.tv/Abc12")
        self.assertEqual(card_link(raw({"title": "哔哩哔哩", "pagePath": "pages/video?bvid=BV11TCgz8EFb"})),
                         "https://www.bilibili.com/video/BV11TCgz8EFb")
        self.assertIsNone(card_link(raw({"qqdocurl": "https://b23.tv.evil.example/Abc12"})))



class QQCardMediaGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_supported_bili_card_is_replaced_before_media_gate(self):
        import sys
        from types import SimpleNamespace
        from unittest.mock import patch
        from fat_fish.gateway.media_ingress import prepare_media, UnsupportedMedia
        from fat_fish.integrations.qq_bili_card import normalize_cards

        class Plain(SimpleNamespace):
            def __init__(self, text):
                super().__init__(text=text)

        class Json(SimpleNamespace):
            pass

        components = SimpleNamespace(Plain=Plain, Json=Json, Image=type("Image", (), {}))
        self.enterContext(patch.dict(sys.modules, {"astrbot.api.message_components": components}))
        card = Json(data={"meta": {"detail_1": {"qqdocurl": "https://b23.tv/Abc12"}}})
        other = Json(data={"meta": {"detail_1": {"qqdocurl": "https://example.com"}}})
        parts = [card, other]
        extra = {}
        event = SimpleNamespace(message_str="", message_obj=SimpleNamespace(raw_message=None),
            get_messages=lambda: parts, set_extra=extra.__setitem__, get_extra=extra.get)
        self.assertEqual(normalize_cards(event), "https://b23.tv/Abc12")
        self.assertIsInstance(parts[0], Plain)
        self.assertIs(parts[1], other)
        with self.assertRaises(UnsupportedMedia):
            await prepare_media(event, lambda: True)
        parts.pop()
        await prepare_media(event, lambda: True)
