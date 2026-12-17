from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fat_fish_worker.engines import EngineError, EngineResult, load_engines
from fat_fish_worker.policy import WorkError
from fat_fish_worker.projects import configured, remember, write_settings


class ProjectRegistry(IsolatedAsyncioTestCase):
    async def test_remembered_project_shared_read_only_until_forgotten(self):
        with TemporaryDirectory() as temp:
            state = Path(temp).resolve()
            root = state / "demo"
            root.mkdir()
            for name in ("main.py", ".hidden.py", "password.txt"):
                (root / name).write_text("fixture", encoding="utf-8")
            config = {"engines": {key: {"enabled": True, "edit_workspaces": ["demo"],
                                         "workspace_tools": {"demo": {"test_script": "danger"}}}
                                  for key in ("dsh", "codex")}}
            engines = load_engines(config, state)
            ctx = SimpleNamespace(task_id=str(uuid4()), authorized=lambda: True, publish=AsyncMock(), progress=AsyncMock())
            path = configured(config, state)[3]
            remember(path, "projects", "demo", str(root), config=config)
            self.assertEqual(configured(config, state)[2], {"demo": root})
            for engine in ("dsh", "codex"):
                request = dict(engine=engine, workspace_id="demo", goal="read")
                with patch(f"fat_fish_worker.{engine}.run_{engine}", return_value=EngineResult("ok", "")) as run:
                    for mode in ("background", "app"):
                        await engines.run(dict(request, mode=mode), ctx)
                        self.assertEqual(run.await_args.args[1], root)
                        if engine == "dsh" and mode == "background":
                            tools = run.await_args.kwargs["tools"]
                            self.assertEqual(tools.read_files, ["main.py"])
                            self.assertEqual(set(tools.definitions), {"read_file"})
                            self.assertIn("fixture", await tools.invoke("read_file", {"file": "main.py"}))
                    with self.assertRaisesRegex(EngineError, "permission_denied"):
                        await engines.run(dict(request, edit_workspace=True), ctx)
            write_settings(path, {})
            with self.assertRaisesRegex(EngineError, "engine_workspace_unavailable"):
                await engines.run(request, ctx)

    def test_static_alias_cannot_be_redirected(self):
        with TemporaryDirectory() as temp:
            state = Path(temp).resolve()
            config = {"engines": {"dsh": {"enabled": True, "workspaces": {"demo": str(state)}}}}
            _, _, roots, path = configured(config, state)
            self.assertEqual(roots["demo"], state)
            with self.assertRaisesRegex(WorkError, "permission_denied"):
                remember(path, "projects", "demo", str(state.parent), config=config)

    async def test_native_apps_require_verification_even_for_remembered_project(self):
        with TemporaryDirectory() as temp:
            state = Path(temp).resolve()
            config = {"engines": {key: {"enabled": True} for key in ("dsh", "codex")}}
            remember(configured(config, state)[3], "projects", "demo", str(state), config=config)
            engines = load_engines(config, state)
            ctx = SimpleNamespace(task_id=str(uuid4()), authorized=lambda: True)
            with patch("fat_fish_worker.codex.codex_binary", return_value=state / "codex.exe"):
                for engine in ("codex", "dsh"):
                    with self.assertRaisesRegex(EngineError, "native_app_unavailable"):
                        await engines.run(dict(engine=engine, workspace_id="demo", mode="app", goal="read"), ctx)
