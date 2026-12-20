from pathlib import Path
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from fat_fish_worker import handoff
from fat_fish_worker.engines import EngineError


class DesktopLaunch(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.binary = Path.cwd() / "DeepSeek Harness.exe"
        self.enterContext(patch.dict("os.environ", SYSTEMROOT=str(Path.cwd())))
        self.verify = self.enterContext(patch.object(handoff, "verified_installation",
                                                    return_value=(self.binary, Path("app.asar"))))
        self.listed = self.enterContext(patch("fat_fish_worker.scripts.run_process",
                                             return_value=dict(returncode=0, stdout=b"")))
        self.launch = self.enterContext(patch.object(handoff, "_launch_desktop"))
        self.enterContext(patch.object(handoff, "registered_path", return_value=Path.cwd()))
        self.desktop = {"home": str(Path.cwd()), "token_file": "file"}
        self.online = AsyncMock(side_effect=[False, True])

    async def run_app(self):
        await handoff._ensure_desktop({}, self.desktop, Path.cwd(), "fixture", self.online)

    async def test_verified_gui_once_without_inheriting_node_or_token(self):
        await self.run_app()
        self.verify.assert_called_once_with({}, archive=True)
        self.launch.assert_called_once()
        binary, env = self.launch.call_args.args
        self.assertEqual(binary, self.binary)
        self.assertNotIn("ELECTRON_RUN_AS_NODE", env)
        self.assertNotIn("FFA_WORK_DSH_DESKTOP_TOKEN", env)

    async def test_already_starting_waits_for_authenticated_bridge(self):
        self.listed.return_value["stdout"] = b'"DeepSeek Harness.exe"'
        await self.run_app()
        self.launch.assert_not_called()
        self.assertEqual(self.online.await_count, 2)

    async def test_digest_failure_prevents_launch(self):
        self.verify.side_effect = EngineError("engine_unavailable")
        with self.assertRaises(EngineError):
            await self.run_app()
        self.launch.assert_not_called()
