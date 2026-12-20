"""Desktop activation tests never start or stop any installed application."""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fat_fish_worker import codex, codex_desktop as desktop
from fat_fish_worker.engines import EngineError


class CodexDesktopTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.package = self.root / "OpenAI.Codex_26.1215.2850.0_x64__2p2nqsd0c76g0"
        self.binary = self.package / "app" / "resources" / "codex.exe"
        self.binary.parent.mkdir(parents=True)
        self.binary.touch()
        self.gui = self.package / "app" / "ChatGPT.exe"
        self.gui.touch()
        self.options = {"distribution": "store", "app_verified": True}
        self.context = SimpleNamespace(authorized=Mock(return_value=True), live=Mock(return_value=True))
        self.enterContext(patch.object(desktop, "_WINDOWS", True))
        self.enterContext(patch.object(desktop, "_LOCK", asyncio.Lock()))
        self.launch = self.enterContext(patch.object(desktop.os, "startfile", create=True))
        self.query = self.enterContext(patch.object(desktop, "_store_query", new_callable=AsyncMock))
        self.row = {"gui": str(self.gui), "signer": "OpenAI OpCo, LLC", "running": True}

    def ensure(self, **options):
        return desktop.ensure_desktop({**self.options, **options}, self.binary, self.context)

    async def test_running_chatgpt_or_legacy_codex_executable_is_not_disturbed(self):
        for name in ("ChatGPT.exe", "Codex.exe"):
            gui = self.gui.with_name(name)
            gui.touch()
            self.query.return_value = dict(self.row, gui=str(gui))
            await self.ensure()
        self.launch.assert_not_called()

    async def test_relocated_store_package_but_not_redirected_executable(self):
        registered = self.root / "WindowsApps" / self.package.name
        registered_gui = registered / "app" / self.gui.name
        self.query.return_value = dict(self.row, gui=str(registered_gui))
        with patch.object(Path, "resolve", side_effect=[self.package, self.gui]), \
                patch.object(Path, "is_file", return_value=True):
            await self.ensure()
        with patch.object(Path, "resolve", side_effect=[self.package, self.root / self.gui.name]), \
                patch.object(Path, "is_file", return_value=True):
            with self.assertRaisesRegex(EngineError, "codex_store_untrusted"):
                await self.ensure()
        self.launch.assert_not_called()

    async def test_closed_app_activated_once_then_confirmed_in_same_session(self):
        self.query.side_effect = [dict(self.row, running=False), self.row, self.row]
        await asyncio.gather(self.ensure(), self.ensure())
        self.launch.assert_called_once_with("shell:AppsFolder\\OpenAI.Codex_2p2nqsd0c76g0!App")
        self.assertEqual(self.query.await_count, 3)
        self.assertIn("$wait = 6", self.query.await_args_list[1].args[0])

    async def test_disabled_unverified_and_standalone_cli_never_launch(self):
        await self.ensure(start_when_closed=False)
        await self.ensure(desktop={"start_when_closed": False})
        await self.ensure(app_verified=False)
        await desktop.ensure_desktop({"app_verified": True}, self.root / "codex.exe", self.context)
        self.query.assert_not_awaited()
        self.launch.assert_not_called()

    async def test_mismatched_package_signature_or_process_state_cannot_trigger_launch(self):
        for attrs in (dict(gui=str(self.binary)), dict(gui=str(self.root / "ChatGPT.exe")),
                      dict(signer="unknown"), dict(running=0)):
            self.query.return_value = {**self.row, "running": False, **attrs}
            with self.assertRaisesRegex(EngineError, "codex_store_untrusted"):
                await self.ensure()
        self.launch.assert_not_called()

    async def test_revoked_lease_and_failed_confirmation_are_not_success(self):
        self.query.return_value = dict(self.row, running=False)
        self.context.authorized.side_effect = [True, False]
        with self.assertRaisesRegex(EngineError, "permission_denied"):
            await self.ensure()
        self.launch.assert_not_called()
        self.context.authorized.side_effect = None
        with self.assertRaisesRegex(EngineError, "native_app_unavailable"):
            await self.ensure()
        self.launch.assert_called_once()
        self.launch.side_effect = OSError()
        with self.assertRaisesRegex(EngineError, "native_app_unavailable"):
            await self.ensure()

    async def test_activation_scoped_to_app_session_and_not_model_queries_or_background(self):
        models = [{"model": codex.DEFAULT_MODEL, "efforts": [codex.DEFAULT_EFFORT]}]
        server = SimpleNamespace(models=AsyncMock(return_value=models), run=AsyncMock(return_value="ok"))

        @asynccontextmanager
        async def open_server(*args, **kwargs):
            yield server

        with patch.object(codex, "_server_options", return_value=(self.binary, {})), \
                patch("fat_fish_worker.codex_app_server.open_server", open_server):
            await codex.codex_models(self.options, self.root)
            with patch("fat_fish_worker.scripts.run_process", side_effect=RuntimeError("background runner")):
                with self.assertRaisesRegex(RuntimeError, "background runner"):
                    await codex.run_codex(self.options, self.root, "private", "background",
                                          SimpleNamespace(progress=AsyncMock()), self.root)
            self.query.assert_not_awaited()
            self.query.side_effect = [dict(self.row, running=False), self.row]
            answer = await codex.run_codex(self.options, self.root, "private", "app", self.context, self.root)
            self.assertEqual(answer, "ok")
            self.launch.assert_called_once_with(desktop._APP)
            server.run.assert_awaited_once()
