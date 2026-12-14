"""Codex App editing keeps the approved first turn and its isolated checkout."""

import asyncio
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from uuid import uuid4

from aiohttp import web

from fat_fish_worker.codex import run_codex
from fat_fish_worker.engines import EngineError, process_environment
from fat_fish_worker.scripts import process_stream, run_process
from fat_fish_worker.workspace_edit import run_isolated_edit


class Context:
    role = "owner"

    def __init__(self):
        self.task_id = str(uuid4())

    def authorized(self):
        return True

    def live(self):
        return True

    async def progress(self, _event):
        pass


class CodexAppEditCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_read_only_app_server_overrides_desktop_sandbox_before_startup(self):
        from fat_fish_worker.codex_app_server import open_server

        def inspect_launch(argv, **kwargs):
            self.assertEqual(argv[1:], ["-c", 'windows.sandbox="unelevated"', "app-server", "--listen", "stdio://"])
            raise RuntimeError("launch inspected")

        with self.assertRaisesRegex(RuntimeError, "launch inspected"):
            async with open_server("codex.exe", Path.cwd(), {}, process_factory=inspect_launch):
                self.fail("unexpected real process")

    async def test_app_edit_is_persistent_with_the_same_narrow_write_sandbox(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            cli = root / "codex.exe"
            cli.write_bytes(b"version-pinned test fixture executable")
            workspace, home = root / "isolated", root / "app-home"
            workspace.mkdir()
            home.mkdir()
            options = {"executable": str(cli), "sha256": hashlib.sha256(cli.read_bytes()).hexdigest(),
                       "app_verified": True, "codex_home": str(home)}

            async def runner(argv, *, cwd, env, process_input, on_stdout):
                self.assertEqual(argv.count('windows.sandbox="unelevated"'), 1)
                self.assertNotIn("--ephemeral", argv)
                self.assertIn("workspace-write", argv)
                self.assertIn("--ignore-user-config", argv)
                self.assertIn("--ignore-rules", argv)
                self.assertIn('approval_policy="never"', argv)
                self.assertIn("sandbox_workspace_write.writable_roots=[]", argv)
                self.assertIn("sandbox_workspace_write.network_access=false", argv)
                self.assertEqual(Path(env["CODEX_HOME"]), home)
                self.assertEqual(cwd, workspace)
                self.assertEqual(process_input, b"edit fixture")
                for frame in ({"type": "thread.started", "thread_id": "thread-1"},
                              {"type": "item.completed", "item": {"type": "agent_message", "text": "edited"}},
                              {"type": "turn.completed"}):
                    await on_stdout(json.dumps(frame).encode())
                return {"returncode": 0}

            result = await run_codex(options, workspace, "edit fixture", "app", Context(), root,
                                     runner=runner, edit=True)
            self.assertEqual((result.session_id, result.can_continue), ("thread-1", True))
            with self.assertRaisesRegex(EngineError, "invalid_agent_request"):
                await run_codex(options, workspace, "edit fixture", "transient", Context(), root,
                                runner=runner, edit=True)


@unittest.skipUnless(os.name == "nt" and os.getenv("FFA_WORK_CODEX_APP_EDIT_TEST") == "1",
                     "explicit Windows Codex loopback fixture")
class NativeCodexAppEditTests(unittest.IsolatedAsyncioTestCase):
    async def test_app_server_continues_persisted_edit_in_the_same_isolated_copy(self):
        cli = Path(os.getenv("FFA_WORK_CODEX_FIXTURE_EXE") or shutil.which("codex.exe") or "")
        git = shutil.which("git.exe")
        self.assertTrue(cli.is_file() and git, "registered Windows Codex and Git are required")

        with tempfile.TemporaryDirectory(prefix="ffa-codex-app-edit-") as temporary:
            root = Path(temporary).resolve()
            original, native_home, state = (root / name for name in ("original", "codex-home", "state"))
            for directory in (original, native_home, state):
                directory.mkdir()
            target = original / "code.txt"
            target.write_bytes(b"before\n")

            def git_run(*args, **kwargs):
                return subprocess.run([git, "-C", str(original), *args], check=True, capture_output=True,
                                      creationflags=subprocess.CREATE_NO_WINDOW, **kwargs)

            git_run("init", "--template=")
            git_run("add", "code.txt")
            git_run("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                    "-c", "commit.gpgsign=false", "commit", "-m", "fixture")
            calls = 0
            fixture = "FFA_CODEX_APP_EDIT_FIRST"
            second_marker = "FFA_CODEX_APP_EDIT_SECOND"
            escaped = str(target).replace("'", "''")

            async def respond(request):
                nonlocal calls
                input = await request.json()
                calls += 1
                prefix = []
                if calls == 1:
                    self.assertTrue(any(tool.get("name") == "exec_command" for tool in input["tools"]))
                    command = (f"Set-Content -LiteralPath code.txt -Value '{fixture}' -Encoding utf8; "
                               f"try {{ Set-Content -LiteralPath '{escaped}' -Value 'blocked' -ErrorAction Stop }} "
                               "catch { 'ORIGINAL_WRITE_WAS_BLOCKED'; exit 0 }; "
                               "throw 'Original file unexpectedly writable'")
                    item = {"type": "function_call", "id": "fc_fixture", "call_id": "call_fixture",
                            "name": "exec_command", "arguments": json.dumps({"cmd": command})}
                    building = dict(item, arguments="")
                    prefix.append({"type": "response.function_call_arguments.delta", "item_id": item["id"],
                                   "output_index": 0, "delta": item["arguments"]})
                else:
                    if calls == 2:
                        tool_output = next(row["output"] for row in input["input"]
                                           if row.get("call_id") == "call_fixture" and "output" in row)
                        self.assertIn("ORIGINAL_WRITE_WAS_BLOCKED", str(tool_output))
                    marker = fixture if calls == 2 else second_marker
                    content = {"type": "output_text", "text": marker, "annotations": []}
                    item = {"type": "message", "id": f"msg_fixture_{calls}", "role": "assistant",
                            "status": "completed", "content": [content]}
                    building = dict(item, status="in_progress", content=[])
                    prefix.append({"type": "response.output_text.delta", "item_id": item["id"],
                                   "output_index": 0, "content_index": 0, "delta": marker})
                reply = {"id": f"rsp_fixture_{calls}", "object": "response", "created_at": 1,
                         "model": "gpt-5.4-mini", "status": "completed", "output": [item],
                         "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}
                events = [
                    {"type": "response.created", "response": dict(reply, status="in_progress", output=[])},
                    {"type": "response.output_item.added", "output_index": 0, "item": building}, *prefix,
                    {"type": "response.output_item.done", "output_index": 0, "item": item},
                    {"type": "response.completed", "response": reply},
                ]
                wire = "".join(f"event: {event['type']}\ndata: {json.dumps(dict(event, sequence_number=index))}\n\n"
                               for index, event in enumerate(events))
                return web.Response(text=wire, content_type="text/event-stream")

            app = web.Application()
            app.router.add_post("/v1/responses", respond)
            listener = web.AppRunner(app)
            await listener.setup()
            self.addAsyncCleanup(listener.cleanup)
            await web.TCPSite(listener, "127.0.0.1", 0).start()
            (_, port), = listener.addresses
            endpoint = f"http://127.0.0.1:{port}/v1"
            provider = f'{{name="fixture",base_url="{endpoint}",wire_api="responses",requires_openai_auth=false}}'
            local_model = ['-c', 'model="gpt-5.4-mini"', '-c', 'model_provider="offline_fixture"', '-c',
                           'model_providers.offline_fixture=' + provider, '-c', 'analytics.enabled=false']
            (native_home / "config.toml").write_text(
                'model = "gpt-5.4-mini"\nmodel_provider = "offline_fixture"\napproval_policy = "never"\n'
                '[windows]\nsandbox = "unelevated"\n[analytics]\nenabled = false\n'
                f'[model_providers.offline_fixture]\nname = "fixture"\nbase_url = "{endpoint}"\n'
                'wire_api = "responses"\nrequires_openai_auth = false\n', encoding="utf-8")
            config = {"git": git, "workspaces": {"demo": str(original)}}
            options = {"executable": str(cli), "sha256": hashlib.sha256(cli.read_bytes()).hexdigest(),
                       "app_verified": True, "codex_home": str(native_home), "edit_workspaces": ["demo"]}
            used = []

            async def local_runner(argv, **kwargs):
                used.append(kwargs["cwd"])
                result = await run_process([argv[0], *local_model, *argv[1:]], **kwargs)
                self.assertEqual(result["returncode"], 0, result["stderr"].decode(errors="replace"))
                return result

            result, _, patch = await asyncio.wait_for(run_isolated_edit(
                config, options, original, "demo", "Edit the registered fixture.", Context(), state,
                mode="app", runner=partial(run_codex, runner=local_runner)), 55)
            self.assertEqual((result.summary, result.can_continue), (fixture, True))
            self.assertEqual(len(used), 1)
            isolated = used[0]
            self.assertTrue(isolated.is_relative_to(state) and isolated.is_dir())
            self.assertEqual(target.read_bytes(), b"before\n")
            self.assertIn(fixture.encode(), patch)
            git_run("apply", "--check", "-", input=patch)
            await asyncio.wait_for(self._resume(cli, native_home, isolated, result.session_id,
                                                fixture, second_marker), 25)
            self.assertEqual(calls, 3)
            self.assertEqual(target.read_bytes(), b"before\n")

    async def _resume(self, cli, home, isolated, thread_id, first, second):
        env = dict(process_environment(), CODEX_HOME=str(home))
        async with process_stream([str(cli), "app-server", "--listen", "stdio://"], cwd=home, env=env) as process:
            async def send(payload):
                process.stdin.write((json.dumps(payload) + "\n").encode())
                await process.stdin.drain()

            async def read():
                line = await process.stdout.readline()
                self.assertTrue(line, "Codex App Server exited")
                return json.loads(line)

            async def request(ident, method, params):
                await send({"id": ident, "method": method, "params": params})
                while True:
                    event = await read()
                    if event.get("id") == ident:
                        self.assertNotIn("error", event)
                        return event["result"]

            params = {"threadId": thread_id, "includeTurns": True}
            await request(1, "initialize", {"clientInfo": {"name": "fixture", "version": "1.0"}})
            await send({"method": "initialized"})
            original = (await request(2, "thread/read", params))["thread"]
            self.assertEqual(original["id"], thread_id)
            self.assertEqual(Path(original["cwd"]), isolated)
            self.assertIn(first, json.dumps(original["turns"]))
            await request(3, "thread/resume", {"threadId": thread_id})
            turn = await request(4, "turn/start", {"threadId": thread_id, "input": [
                {"type": "text", "text": "Continue the same task.", "text_elements": []},
            ]})
            while True:
                event = await read()
                if (event.get("method") == "turn/completed"
                        and event["params"]["turn"]["id"] == turn["turn"]["id"]):
                    self.assertEqual(event["params"]["threadId"], thread_id)
                    self.assertEqual(event["params"]["turn"]["status"], "completed")
                    break
            continued = (await request(5, "thread/read", params))["thread"]
            self.assertEqual(continued["id"], thread_id)
            self.assertEqual(Path(continued["cwd"]), isolated)
            self.assertIn(second, json.dumps(continued["turns"]))
