"""Offline checks for the supported DeepSeek-only Linux launcher."""
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch


FILE = Path(__file__).resolve().parents[1] / "examples/config/dsh-deepseek-bwrap.py"
SPEC = importlib.util.spec_from_file_location("dsh_deepseek_launcher", FILE)
launcher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(launcher)


class DshModelLauncherTests(unittest.TestCase):
    def test_model_relay_allows_only_the_task_evidence_tool(self):
        data = {"model": "deepseek-v4-flash", "stream": True,
                "messages": [{"role": "user", "content": "synthetic"}],
                "tools": [{"name": launcher.EVIDENCE_TOOL, "input_schema": {}}],
                "tool_choice": {"type": "tool", "name": launcher.EVIDENCE_TOOL},
                "mcp_servers": [{"url": "https://example.invalid"}]}
        body = json.loads(launcher.model_request(json.dumps(data).encode()))
        self.assertEqual(body["model"], "deepseek-flash")
        self.assertEqual(body["tool_choice"]["name"], launcher.EVIDENCE_TOOL)
        self.assertNotIn("mcp_servers", body)
        self.assertLessEqual(body["max_tokens"], 4096)

        for change in ({"tools": [{"name": "web_search", "input_schema": {}}]},
                       {"tool_choice": {"type": "tool", "name": "other"}},
                       {"stream": False}, {"model": "unknown"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                launcher.model_request(json.dumps({**data, **change}).encode())

    def test_launch_keys_never_go_into_the_sandbox_environment(self):
        from tempfile import TemporaryDirectory

        for key in (None, "synthetic-fixture-key"):
            with self.subTest(key=bool(key)), TemporaryDirectory(dir=Path.cwd()) as folder:
                scratch = Path(folder).resolve() / "ffa-dsh-fixture"
                scratch.mkdir()
                (scratch / "home").mkdir()
                (scratch / "work").mkdir()
                patchfile = scratch / "overlay.yml"
                patchfile.touch()
                env = {"UNRELATED_SECRET": "fixture"}
                if key:
                    env["DEEPSEEK_API_KEY"] = key
                broker = SimpleNamespace(shutdown=lambda: None, server_close=lambda: None)
                with patch.dict(os.environ, env, clear=True), patch.object(
                    launcher, "start_broker", return_value=broker,
                ) as start, patch.object(launcher.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as run:
                    self.assertEqual(launcher.launch(scratch, patchfile), 0)
                self.assertNotIn("DEEPSEEK_API_KEY", run.call_args.kwargs["env"])
                self.assertNotIn("UNRELATED_SECRET", run.call_args.kwargs["env"])
                self.assertNotIn(key, run.call_args.args[0])
                self.assertIn("--unshare-all", run.call_args.args[0])
                if key:
                    start.assert_called_once_with(scratch / "model.egress", key)
                    self.assertIn("/ffa-model.sock", run.call_args.args[0])
                else:
                    start.assert_not_called()
                    self.assertNotIn("/ffa-model.sock", run.call_args.args[0])
