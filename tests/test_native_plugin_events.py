"""Scope, dispatch and revocation checks without an account or a real provider."""
import asyncio
from contextvars import copy_context
from dataclasses import replace
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fat_fish.communication.model import ChatKind, Conversation, ProviderId
from fat_fish.core.identity import Role
from fat_fish.gateway.platform_gateway import PlatformGateway
from fat_fish.permissions.native_plugins import (
    BASELINE, call_scoped, command_allowed, filter_matches, grants, is_current, load_grants,
    origin, visible_plugins,
)
from fat_fish.permissions.service import Admission


class NativePluginTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.scope = dict(platform="qq", instance="test", bot="900", kind="group", peer="42", thread="42")
        self.room = Conversation(ProviderId("qq", "test"), "900", ChatKind.GROUP, "42", "42")
        self.plugin = dict(**self.scope, admin=True, commands=True, participate=True)
        self.rows = {"example": self.plugin, "other": dict(self.scope)}
        self.admission = Admission("principal", Role.OWNER, "smart")
        self.data = {"_ffa_platform_admission": self.admission, "_ffa_native_grants": lambda: self.rows,
                     "_ffa_platform_authorize": lambda: True}
        self.event = SimpleNamespace(role="member", message_str="hello", get_extra=self.data.get,
                                     set_extra=self.data.__setitem__)

    def test_scope_matches_all_fields_and_rejects_duplicate_or_invalid_grants(self):
        with TemporaryDirectory() as d:
            path = Path(d) / "grants.json"
            self.assertEqual(load_grants(path, self.room), {})
            path.write_text("{", encoding="utf-8")
            self.assertEqual(load_grants(path, self.room), {})
            for rows in ([self.plugin], [self.plugin, self.plugin], [None], []):
                path.write_text(json.dumps({"plugins": {"example": rows}}), encoding="utf-8")
                self.assertEqual(load_grants(path, self.room), {"example": self.plugin} if rows == [self.plugin] else {})
            for k in self.scope:
                for bad in (None, "other"):
                    path.write_text(json.dumps({"plugins": {"example": [dict(self.plugin, **{k: bad})]}}),
                                    encoding="utf-8")
                    self.assertFalse(load_grants(path, self.room), k)

    def test_native_command_requires_original_input_and_grant(self):
        self.assertFalse(command_allowed(self.event, "example"))
        self.data["_ffa_reply_is_command"] = True
        self.assertTrue(command_allowed(self.event, "example"))
        self.assertFalse(command_allowed(self.event, "other"))
        self.data["_ffa_platform_admission"] = replace(self.admission, role=Role.MEMBER)
        self.assertFalse(command_allowed(self.event, "example"))
        self.plugin["commands"] = ["helpme"]
        self.event.message_str = "/helpme arg"
        self.assertTrue(command_allowed(self.event, "example"))
        self.event.message_str = "helpme_extra"
        self.assertFalse(command_allowed(self.event, "example"))
        self.event.message_str = "helpme"
        for field in ("_ffa_material", "_ffa_original_input"):
            self.data[field] = True
            self.assertFalse(command_allowed(self.event, "example"))
            self.data.pop(field)
        self.rows.clear()
        self.assertFalse(command_allowed(self.event, "example"))

    def test_market_inherits_only_verified_global_roles(self):
        with TemporaryDirectory() as d:
            path = Path(d) / "grants.json"
            digest = "a" * 64
            path.with_name("plugin-inventory.json").write_text(json.dumps(
                {"schema": 1, "plugins": {"example": {"sha256": digest}}}))
            for role in (Role.OWNER, Role.ADMIN, Role.MEMBER, Role.VISITOR):
                admission = replace(self.admission, role=role, room_moderator=True)
                self.data["_ffa_platform_admission"] = admission
                self.rows = load_grants(path, self.room, admission=admission)
                checker = Mock()
                checker.filter.side_effect = lambda event, _: event.role == "admin"
                self.assertEqual(filter_matches(self.event, "example", checker, {}),
                                 role in (Role.OWNER, Role.ADMIN))
                self.assertEqual(self.event.role, "member")
                self.assertNotIn("tools", self.rows["example"])
            path.write_text(json.dumps({"plugins": {"example": [
                dict(self.scope, admin=False, commands=True, plugin_sha256=digest)]}}))
            self.assertFalse(load_grants(path, self.room, admission=self.admission)["example"]["admin"])

    def test_link_dialog_filters_only_approved_automatic_handler(self):
        from fat_fish.permissions.native_plugins import prefer_specific_commands
        self.plugin["link_dialog"] = frozenset({"preview"})
        stars = {k: SimpleNamespace(name=k) for k in self.rows}
        handlers = [SimpleNamespace(handler_module_path=module, handler_name=name, event_filters=filters)
                    for module, name, filters in (
                        ("example", "preview", [object(), object()]),
                        ("example", "other", []),
                        ("other", "preview", []),
                        ("example", "preview", [Mock()]),
                        ("example", "preview", [SimpleNamespace(get_complete_command_names=lambda: [])]))]

        def chosen(text, **fields):
            self.event.message_str = text
            self.data["_ffa_message_event"] = SimpleNamespace(text=text, **fields)
            return prefer_specific_commands(self.event, handlers, stars, Mock)

        for text in ("https://example.org", "【标题】 https://b23.tv/abc", "《分享》\nhttps://example.org",
                     "https://a.test/1 https://b.test/2", "/preview https://a.test/ text", "just text"):
            self.assertEqual(chosen(text), handlers)
        for text in ("https://a.test/ 看看", "观点如何？https://b23.tv/abc", "what? HTTPS://example.org"):
            self.assertEqual(chosen(text), handlers[1:])
        self.assertEqual(chosen(text, media=(object(),)), handlers)
        for key in ("_ffa_reply_is_command", "_ffa_material"):
            self.data[key] = True
            self.assertEqual(chosen(text), handlers)
            del self.data[key]
        self.plugin.pop("link_dialog")
        self.assertEqual(chosen(text), handlers)

    def test_link_dialog_needs_approved_inventory_entry(self):
        with TemporaryDirectory() as d:
            root = Path(d)
            path = root / "private/grants.json"
            path.parent.mkdir()
            digest = "a" * 64
            row = {"sha256": digest, "features": ["intercept"]}
            path.with_name("plugin-inventory.json").write_text(json.dumps({
                "schema": 1, "plugins": {"example": row, "plain": {"sha256": digest}}}))
            text = "review https://example.org"
            with patch("fat_fish_management.plugin_dialog.active_handlers", return_value=frozenset({"preview"})) as read:
                load_grants(path, self.room, command_text="hello")
                read.assert_not_called()
                grant = load_grants(path, self.room, command_text=text)
                read.assert_called_once_with(root, row)
                self.assertNotIn("link_dialog", grant["plain"])
                self.assertEqual(grant["example"]["link_dialog"], frozenset({"preview"}))
                read.return_value = frozenset()
                path.write_text(json.dumps({"plugins": {"example": [dict(
                    self.plugin, plugin_sha256=digest, link_dialog=["preview"])]}}))
                self.assertNotIn("link_dialog", load_grants(path, self.room, command_text=text)["example"])

    def test_sid_only_exposes_original_builtin(self):
        from fat_fish.permissions.native_plugins import prefer_specific_commands
        with TemporaryDirectory() as d:
            path = Path(d) / "grants.json"
            for text in ("sid", "/sid extra", "/admin", "/help"):
                self.assertNotIn("builtin_commands", load_grants(
                    path, self.room, admission=self.admission, command_text=text))
            self.rows = load_grants(path, self.room, admission=self.admission, command_text="/sid")
            self.data.update(_ffa_reply_is_command=True, _ffa_native_command_fallback=True)
            self.event.message_str = "sid"
            self.assertTrue(command_allowed(self.event, "builtin_commands"))
            module = "astrbot.builtin_stars.builtin_commands.main"
            handlers = [SimpleNamespace(handler_module_path=module, handler_name=name, event_filters=[])
                        for name in ("sid", "admin")]
            stars = {module: SimpleNamespace(name="builtin_commands")}
            self.assertEqual(prefer_specific_commands(self.event, handlers, stars, Mock), handlers[:1])
            self.data["_ffa_native_command_fallback"] = False
            self.assertFalse(prefer_specific_commands(self.event, handlers, stars, Mock))

    async def test_admin_role_is_per_handler_and_does_not_leak_across_yield(self):
        checker = Mock()
        checker.filter.side_effect = lambda event, _: event.role == "admin"
        self.assertTrue(filter_matches(self.event, "example", checker, {}))
        self.assertFalse(filter_matches(self.event, "other", checker, {}))

        async def handler():
            yield self.event.role
            raise asyncio.CancelledError()

        wrapped = call_scoped(self.event, "example", handler())
        self.assertEqual(await anext(wrapped), "admin")
        self.assertEqual(self.event.role, "member")
        with self.assertRaises(asyncio.CancelledError):
            await anext(wrapped)
        self.assertEqual(self.event.role, "member")
        self.data["_ffa_platform_admission"] = replace(self.admission, role=Role.MEMBER, room_moderator=True)
        self.assertFalse(filter_matches(self.event, "example", checker, {}))

    async def test_batch_dispatch_rechecks_entire_approval_before_output(self):
        self.data["_ffa_native_selected"] = {"example"}
        self.event.get_result = lambda: None
        seen = []
        plans = [dict(handler=h, phase="output", code="def adapt(text):\n    return text")
                 for h in ("reply", "lobby")]
        self.plugin["adapter"] = {"adapters": plans}

        async def callback(revoke):
            if revoke:
                self.plugin.pop("adapter", None)
            yield None

        from unittest.mock import patch
        with patch("fat_fish.permissions.plugin_adapter.after_handler",
                   side_effect=lambda event, plan, previous: seen.append(plan["handler"])):
            for name, revoke in (("reply", False), ("other", False), ("lobby", False), ("reply", True)):
                async for _ in call_scoped(self.event, "example", callback(revoke), name, "command"):
                    pass
        self.assertEqual(seen, ["reply", "lobby"])

    async def test_renamed_command_view_exists_only_during_authorized_callback(self):
        from fat_fish_management.plugin_overlay import apply_aliases
        handler = SimpleNamespace(handler_name="notes")
        matcher = SimpleNamespace(command_name="note", alias={"memo"}, filter=lambda *_: True,
                                  get_handler_md=lambda: handler)
        handler.event_filters = [matcher]
        apply_aliases(handler, {"note": "note1", "memo": "memo1"}, SimpleNamespace)
        self.data["_ffa_native_selected"] = {"example", "other"}
        self.data["_ffa_reply_is_command"] = True
        self.event.stop_event = Mock()
        for raw, expected in (("note1  help note1", "note  help note1"),
                              ("/memo1 arg", "/memo arg"), ("note10", "note10")):
            self.event.message_str = raw
            self.assertTrue(filter_matches(self.event, "example", matcher, {}))
            self.assertEqual(self.event.message_str, raw)
            seen = []

            async def callback():
                seen.append(self.event.message_str)
                yield None
                seen.append(self.event.message_str)
                raise asyncio.CancelledError()

            for plugin, method, category in (
                ("other", "notes", "command"), ("example", "different", "command"),
                ("example", "notes", "listener"), ("example", "notes", "command"),
            ):
                wrapped = call_scoped(self.event, plugin, callback(), method, category)
                await anext(wrapped)
                self.assertEqual(self.event.message_str, raw)
                with self.assertRaises(asyncio.CancelledError):
                    await anext(wrapped)
                self.assertEqual(self.event.message_str, raw)
            self.assertEqual(seen, [raw] * 6 + [expected] * 2)

    async def test_alias_does_not_rename_unauthorized_or_unselected_callbacks(self):
        self.event.stop_event = Mock()
        self.event.message_str = "note1 help"
        self.data["_ffa_command_view"] = ("example", "notes", "note1 help", "note help")
        seen = []

        async def callback():
            seen.append(self.event.message_str)
            yield None

        async for _ in call_scoped(self.event, "example", callback(), "notes", "command"):
            pass
        self.data["_ffa_native_selected"] = {"example"}
        self.data["_ffa_platform_authorize"] = lambda: False
        async for _ in call_scoped(self.event, "example", callback(), "notes", "command"):
            self.fail("revoked callback ran")
        self.assertEqual(seen, ["note1 help"])
        self.event.stop_event.assert_called_once()

    def test_origin_does_not_outlive_originating_turn(self):
        with origin(self.event, self.data["_ffa_platform_authorize"]):
            self.assertTrue(is_current(self.event))
            self.assertFalse(is_current(SimpleNamespace(**vars(self.event))))
            old = copy_context()
        self.assertFalse(old.run(is_current, self.event))

    async def test_revoked_turn_stops_before_command_callback(self):
        self.data["_ffa_native_selected"] = {"example"}
        self.event.stop_event = Mock()

        async def handler():
            yield "first"
            self.fail("revoked plugin continued")

        wrapped = call_scoped(self.event, "example", handler())
        entities = SimpleNamespace(ProviderRequest=type("ProviderRequest", (), {}))
        with patch.dict("sys.modules", {"astrbot.core.provider.entities": entities}):
            self.assertEqual(await anext(wrapped), "first")
        self.data["_ffa_platform_authorize"] = lambda: False
        with self.assertRaises(StopAsyncIteration):
            await anext(wrapped)
        self.event.stop_event.assert_called_once()

    async def test_smart_plugin_receives_silent_turn_without_default_wake(self):
        capture = object()
        participation = Mock(rooms={(self.room.storage_key, 0): capture}, capture=lambda *a: capture,
                             choose=AsyncMock(return_value=None))
        directory = SimpleNamespace(room_membership_signature=lambda room: "stable")
        gateway = SimpleNamespace(communication=lambda: SimpleNamespace(identities=directory),
                                  _room_signatures={self.room.storage_key: "stable"}, participation=participation,
                                  context=None)
        message = SimpleNamespace(text="hello", conversation=self.room, mentions=())
        self.assertTrue(await PlatformGateway._participate(gateway, message, self.admission, self.event))
        self.assertFalse(self.data.get("_ffa_canonical_wake"))
        participation.choose.assert_not_awaited()
        self.assertEqual(set(visible_plugins(self.event, None)), BASELINE | {"example"})
        self.assertEqual(visible_plugins(self.event, ["other"]), [])
        self.rows.clear()
        self.assertFalse(grants(self.event))
        self.assertFalse(await PlatformGateway._participate(gateway, message, self.admission, self.event))

    def test_unmanaged_event_keeps_host_selection(self):
        self.data.clear()
        self.assertIsNone(visible_plugins(self.event, None))
        self.assertTrue(command_allowed(self.event, "example"))

    async def _check_dialog_input(self, stage, event):
        from astrbot.core.pipeline.waking_check import stage as waking

        future = asyncio.get_running_loop().create_future()
        waiter = SimpleNamespace(session_controller=SimpleNamespace(future=future))
        selector = Mock()
        selector.filter.return_value = "current"
        with patch.object(waking, "FILTERS", [selector]), patch.object(
            waking, "USER_SESSIONS", {"current": waiter}
        ):
            event.stop_event.reset_mock()
            event.message_str = "/dialog-choice 7"
            event.call_llm = False
            await stage.process(event)
            event.stop_event.assert_not_called()
            self.assertEqual(event.message_str, "/dialog-choice 7")
            self.assertTrue(event.call_llm)
            self.assertEqual(self.data.pop("activated_handlers"), [])
            self.assertNotIn("_ffa_native_command_missing", self.data)

            self.data["_ffa_native_command_fallback"] = False
            self.data["_ffa_native_command_only"] = True
            event.message_str = "/dialog-choice"
            await stage.process(event)
            event.stop_event.assert_called_once()
            self.assertNotIn("_ffa_native_command_missing", self.data)
            self.data.pop("_ffa_native_command_only")
            self.data["_ffa_native_command_fallback"] = True
            for key in ("other", "current"):
                if key == "current":
                    future.cancel()
                selector.filter.return_value = key
                event.message_str = "/dialog-choice"
                await stage.process(event)
                self.assertTrue(self.data.pop("_ffa_native_command_missing"))

    @unittest.skipUnless(find_spec("astrbot"), "Requires patched AstrBot")
    async def test_native_alias_filter_and_permission_with_real_waking_stage(self):
        from astrbot.core.pipeline.waking_check.stage import WakingCheckStage, SessionPluginManager
        from astrbot.core.star.filter.command import CommandFilter
        from astrbot.core.star.filter.permission import PermissionType, PermissionTypeFilter
        from astrbot.core.star.star_handler import star_handlers_registry, star_map

        event = self.event
        event._extras = self.data
        event.get_extra = lambda key=None, default=None: self.data if key is None else self.data.get(key, default)
        event.get_messages = lambda: [object()]
        event.is_private_chat = lambda: False
        event.get_platform_name = lambda: "aiocqhttp"
        event.get_sender_id = lambda: "321"
        event.get_group_id = lambda: "42"
        event.is_admin = lambda: event.role == "admin"
        event.get_message_str = lambda: event.message_str
        event.stop_event = Mock()
        stage = WakingCheckStage()
        stage.ignore_bot_self_message = stage.disable_builtin_commands = stage.no_permission_reply = False
        stage.ctx = SimpleNamespace(astrbot_config={"wake_prefix": ["/"]})
        stage._umo_auto_name_recorder = Mock()
        command = CommandFilter("example", alias={"probe"})
        command.handler_params = {}
        handler = SimpleNamespace(handler_module_path="example.main", handler_full_name="example.main.handle",
                                  event_filters=[command, PermissionTypeFilter(PermissionType.ADMIN)])
        async def filtered(event, handlers):
            return handlers

        with (patch.dict(star_map, {"example.main": SimpleNamespace(name="example")}),
              patch.object(star_handlers_registry, "get_handlers_by_event_type", return_value=[handler]),
              patch.object(SessionPluginManager, "filter_handlers_by_session", filtered)):
            self.data["_ffa_reply_is_command"] = True
            event.message_str = "/probe"
            await stage.process(event)
            self.assertEqual(self.data["activated_handlers"], [handler])
            self.assertTrue(event.call_llm)
            self.data["_ffa_native_command_fallback"] = True
            event.is_stopped = lambda: False
            child = CommandFilter("probe help")
            child.handler_params = {}
            detail = SimpleNamespace(handler_module_path="example.main", handler_full_name="example.main.detail",
                                     event_filters=[child])
            for candidates in ([handler, detail], [detail, handler]):
                star_handlers_registry.get_handlers_by_event_type.return_value = candidates
                event.message_str = "/probe help"
                await stage.process(event)
                self.assertEqual(self.data["activated_handlers"], [detail])
            self.data.pop("activated_handlers")
            star_handlers_registry.get_handlers_by_event_type.return_value = []
            event.message_str = "/probe"
            await stage.process(event)
            self.assertTrue(self.data.pop("_ffa_native_command_missing"))
            self.assertNotIn("activated_handlers", self.data)
            await self._check_dialog_input(stage, event)
            event.stop_event.reset_mock()
            star_handlers_registry.get_handlers_by_event_type.return_value = [handler]
            built = "astrbot.builtin_stars.builtin_commands.main"
            star_map[built] = SimpleNamespace(name="builtin_commands")
            self.rows["builtin_commands"] = {"commands": ["sid"]}
            sid = CommandFilter("sid")
            sid.handler_params = {}
            info = SimpleNamespace(handler_module_path=built, handler_name="sid",
                                   handler_full_name=built+".sid", event_filters=[sid])
            star_handlers_registry.get_handlers_by_event_type.return_value = [info]
            event.message_str = "/sid"
            await stage.process(event)
            self.assertEqual(self.data.pop("activated_handlers"), [info])
            self.rows.pop("builtin_commands")
            star_handlers_registry.get_handlers_by_event_type.return_value = [handler]
            self.data.pop("_ffa_native_command_fallback")
            event.message_str = "/probe"
            await stage.process(event)
            self.assertEqual(event.role, "member")
            self.data.pop("activated_handlers")
            event.message_str = "/probe"
            self.plugin["admin"] = False
            self.data["_session_isolated"] = True
            self.assertFalse(filter_matches(event, "example", PermissionTypeFilter(
                PermissionType.SHARED_GROUP_ADMIN), {}))
            await stage.process(event)
            event.stop_event.assert_called_once()
            self.assertNotIn("activated_handlers", self.data)
            # A plugin may omit its own admin filter on a destructive command.
            # A denied /alias must not be handled by a listener or the fallback LLM.
            event.stop_event.reset_mock()
            handler.event_filters = [command]
            self.data["_ffa_platform_admission"] = replace(self.admission, role=Role.MEMBER)
            event.message_str = "/probe"
            await stage.process(event)
            event.stop_event.assert_called_once()
            self.assertNotIn("activated_handlers", self.data)

    @unittest.skipUnless(find_spec("astrbot"), "Requires pinned AstrBot")
    async def test_disabled_and_ambiguous_participants_leave_smart_mode_unchanged(self):
        from astrbot.core.star.session_plugin_manager import SessionPluginManager
        from fat_fish.permissions.native_plugins import active_plugins

        self.event.unified_msg_origin = "test:GroupMessage:42"
        ctx = SimpleNamespace(get_config=lambda **k: {},
                              get_registered_star=lambda name: SimpleNamespace(activated=True))
        with patch.object(SessionPluginManager, "is_plugin_enabled_for_session", return_value=True) as enabled:
            self.assertEqual(await active_plugins(ctx, self.event, self.rows), {"other", "example"})
            self.rows["other"]["participate"] = True
            self.assertEqual(await active_plugins(ctx, self.event, self.rows), set())
            enabled.return_value = False
            self.rows.pop("other")
            self.assertEqual(await active_plugins(ctx, self.event, self.rows), set())
