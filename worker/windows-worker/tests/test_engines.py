import asyncio
import json
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase, skipUnless
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import uuid4

from aiohttp import ClientSession, web

from fat_fish_worker.artifacts import Artifacts
from fat_fish_worker.codex import CodexEvents, codex_proxy_environment, desktop_url
from fat_fish_worker.computer_use import ComputerUse, WindowIdentity
from fat_fish_worker.dsh import DshSession, ModelRelay, result_from_events, run_dsh
from fat_fish_worker.engines import EngineError, EngineResult, Engines, load_engines
from fat_fish_worker.handoff import read_desktop_token, run_desktop_dsh
from fat_fish_worker.project_tools import ProjectTools


class Context:
    task_id = "1a2b3c4d-1111-2222-3333-0123456789ab"
    allowed = True
    role = "owner"

    def authorized(self):
        return self.allowed

    def live(self):
        return self.authorized()

    async def progress(self, event):
        pass


class EngineEvents(TestCase):
    def test_dsh_desktop_token_file_is_exact_bounded_and_does_not_fall_back(self):
        with TemporaryDirectory() as folder, patch.dict(os.environ, {"FFA_WORK_DSH_DESKTOP_TOKEN": "e" * 43}):
            token_file = Path(folder).resolve() / "token"
            configured = {"token_file": str(token_file)}
            self.assertEqual(read_desktop_token({}), "e" * 43)
            with self.assertRaisesRegex(EngineError, "native_app_unavailable"):
                read_desktop_token(configured)
            token_file.write_bytes(b"t" * 43 + b"\r\n")
            self.assertEqual(read_desktop_token(configured), "t" * 43)
            for binary in (b"t" * 43 + b"\n\n", b"x" * 42, b"x" * 131, b"x" * 43 + b" "):
                token_file.write_bytes(binary)
                with self.assertRaisesRegex(EngineError, "native_app_unavailable"):
                    read_desktop_token(configured)
            with self.assertRaisesRegex(EngineError, "native_app_unavailable"):
                read_desktop_token({"token_file": token_file.name})

    def test_codex_retry_needs_completed_turn_and_zero_exit(self):
        trace = CodexEvents()
        for event in (
            {"type": "thread.started", "thread_id": "thread-1"},
            {"type": "error", "message": "Reconnecting... 1/1"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "recovered"}},
        ):
            trace.observe(json.dumps(event))
        with self.assertRaises(EngineError):
            trace.result(0, True)
        trace.observe('{"type":"turn.completed"}')
        self.assertEqual(trace.result(0, True).summary, "recovered")
        with self.assertRaises(EngineError):
            trace.result(1, True)
        trace.observe('{"type":"turn.failed"}')
        with self.assertRaises(EngineError):
            trace.result(0, True)

    def test_codex_windows_proxy_fallback(self):
        options = {"proxy_env": ["HTTPS_PROXY"]}
        with patch.dict(os.environ, {}, clear=True), patch.dict("sys.modules", winreg=MagicMock()):
            import winreg

            self.assertEqual(codex_proxy_environment({}), {})
            winreg.OpenKey.assert_not_called()
            for enabled, server in [(0, "127.0.0.1:3128"), (1, "example.org:3128"), (1, "127.0.0.1:65536")]:
                winreg.QueryValueEx.side_effect = [(enabled, 4), (server, 1)]
                with self.assertRaises(EngineError):
                    codex_proxy_environment(options)
            winreg.QueryValueEx.side_effect = [(1, 4), ("127.0.0.1:3128", 1)]
            self.assertEqual(codex_proxy_environment(options), {"HTTPS_PROXY": "http://127.0.0.1:3128"})
            os.environ["HTTPS_PROXY"] = ""
            with self.assertRaises(EngineError):
                codex_proxy_environment(options)

    def test_codex_only_inherits_configured_proxy_variables_without_credentials(self):
        with patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:3128", "ALL_PROXY": "http://localhost:1",
                                     "NO_PROXY": "localhost,127.0.0.1", "PRIVATE_FIXTURE": "hidden"}, clear=True):
            self.assertEqual(codex_proxy_environment({}), {})
            self.assertEqual(codex_proxy_environment({"proxy_env": ["HTTPS_PROXY", "NO_PROXY"]}), {
                "HTTPS_PROXY": "http://127.0.0.1:3128", "NO_PROXY": "localhost,127.0.0.1",
            })
            for names in (["PRIVATE_FIXTURE"], ["HTTP_PROXY"], ["https_proxy"], [None]):
                with self.assertRaisesRegex(EngineError, "invalid_proxy_configuration"):
                    codex_proxy_environment({"proxy_env": names})
            os.environ["HTTPS_PROXY"] = "http://someone:credential@127.0.0.1:3128"
            with self.assertRaisesRegex(EngineError, "invalid_proxy_configuration"):
                codex_proxy_environment({"proxy_env": ["HTTPS_PROXY"]})
            os.environ["NO_PROXY"] = "http://someone:credential@127.0.0.1:3128"
            with self.assertRaisesRegex(EngineError, "invalid_proxy_configuration"):
                codex_proxy_environment({"proxy_env": ["NO_PROXY"]})

    def test_codex_requires_matching_persistent_thread_and_completion(self):
        trace = CodexEvents()
        for event in (
            {"type": "thread.started", "thread_id": "thread-1"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "report"}},
            {"type": "turn.completed"},
        ):
            trace.observe(json.dumps(event))
        self.assertEqual(trace.result(0, True).session_id, "thread-1")
        self.assertTrue(trace.result(0, True).can_continue)
        self.assertFalse(trace.result(0, False).can_continue)
        self.assertEqual(desktop_url("thread-1"), "codex://threads/thread-1")
        with self.assertRaises(EngineError):
            trace.result(1, True)
        with self.assertRaises(EngineError):
            desktop_url("thread-1?danger=1")

    def test_dsh_success_requires_matching_prompt_and_completed_turn(self):
        events = [
            {"type": "turn/start", "data": {"turn": 0}},
            {"type": "user/message", "data": {"id": "m1"}},
            {"type": "assistant/message", "data": {"turn": 0, "message": {
                "content": [{"type": "reasoning", "text": "private and excluded"},
                            {"type": "text", "text": "validated"}],
            }}},
            {"type": "turn/end", "data": {"turn": 0, "reason": {"kind": "completed"}}},
        ]
        self.assertEqual(result_from_events(events, "work-1", "m1").summary, "validated")
        with self.assertRaises(EngineError):
            result_from_events(events, "work-1", "different")
        with self.assertRaises(EngineError):
            result_from_events(events[:-1], "work-1", "m1")


class EngineAuthorization(IsolatedAsyncioTestCase):
    def test_registered_installation_relocation_keeps_both_digest_pins(self):
        from fat_fish_worker.engines import verified_installation
        with TemporaryDirectory() as tmp:
            old, new = [Path(tmp).resolve() / version / "fixture.exe" for version in ("old", "new")]
            for binary in (old, new):
                (binary.parent / "resources").mkdir(parents=True)
                binary.write_bytes(b"app")
                (binary.parent / "resources/app.asar").write_bytes(b"archive")
            options = {"executable": str(old), "sha256": hashlib.sha256(b"app").hexdigest(),
                       "asar_sha256": hashlib.sha256(b"archive").hexdigest()}
            with patch("fat_fish_worker.engines._installed_paths", return_value=[str(new)]) as discover:
                self.assertEqual(verified_installation(options, archive=True)[0], old)
                discover.assert_not_called()
                old.unlink()
                self.assertEqual(verified_installation(options, archive=True)[0], new)
                (new.parent / "resources/app.asar").write_bytes(b"unknown")
                with self.assertRaises(EngineError):
                    verified_installation(options, archive=True)

    async def test_codex_store_detects_updates_and_rejects_wrong_identity(self):
        from fat_fish_worker.codex import codex_binary

        with TemporaryDirectory() as folder:
            rows = []
            for version in ("26.1201.5006.0", "26.1209.2770.0"):
                name = f"OpenAI.Codex_{version}_x64__2p2nqsd0c76g0"
                path = Path(folder).resolve() / name / "app" / "resources" / "codex.exe"
                path.parent.mkdir(parents=True)
                path.write_bytes(b"test only")
                rows.append({"family": "OpenAI.Codex_2p2nqsd0c76g0",
                             "publisher": "CN=50BDFD77-8903-4850-9FFE-6E8522F64D5B",
                             "signer": "OpenAI OpCo, LLC", "package": name, "location": str(path.parents[2])})
            with patch("fat_fish_worker.codex._store_query", side_effect=[
                    rows[0], rows[1], {**rows[1], "publisher": "CN=Someone Else"},
                    {**rows[1], "signer": "Another Signer"}, {**rows[1], "family": "Another.Package"},
                    {**rows[1], "location": folder}]):
                first = await codex_binary({"distribution": "store"})
                second = await codex_binary({"distribution": "store", "executable": str(first)})
                self.assertEqual(first.parents[2].name, rows[0]["package"])
                self.assertEqual(second.parents[2].name, rows[1]["package"])
                for _ in range(4):
                    with self.assertRaisesRegex(EngineError, "codex_store_untrusted"):
                        await codex_binary({"distribution": "store"})

    async def test_async_questions_are_scoped_deduplicated_and_steered(self):
        from fat_fish_worker.codex_app_server import AppServer

        context = Context()
        context.request = AsyncMock(side_effect=["2", "hello"])
        server = AppServer(None, context)
        server.thread, server.turn = "thread", "turn"
        server.call = AsyncMock(return_value={"turnId": "turn"})
        item = {"type": "agentMessage", "id": "q", "text": "", "questions": [
            {"title": "Format?", "options": ["CSV", "JSON"]}, {"title": "Name?"}]}
        for turn in ("other", "turn", "turn"):
            await server.observe({"method": "item/completed", "params": {
                "threadId": "thread", "turnId": turn, "item": item}})
            if turn == "other":
                self.assertFalse(server.pending_questions)
        self.assertEqual(server.pending_questions, [item["questions"]])
        await server.answer_async_questions(server.pending_questions.pop())
        self.assertIn("2. JSON", context.request.await_args_list[0].args[1]["prompt"])
        server.call.assert_awaited_once_with("turn/steer", {
            "threadId": "thread", "expectedTurnId": "turn",
            "input": [{"type": "text", "text": "Format?：JSON\nName?：hello", "text_elements": []}]})
        self.assertFalse(server.text)

    async def test_codex_native_question_and_bounded_approval_route(self):
        from fat_fish_worker.codex_app_server import AppServer

        context = Context()
        context.request = AsyncMock(side_effect=["1", True])
        with TemporaryDirectory() as folder:
            workspace = Path(folder).resolve()
            server = AppServer(None, context, workspace, edit=True)
            server.thread, server.turn = "thread", "turn"
            server.send = AsyncMock()
            current = {"threadId": "thread", "turnId": "turn"}
            await server.respond(1, "item/tool/requestUserInput", {
                **current, "questions": [{"id": "fmt", "question": "Choose a format",
                                           "options": [{"label": "CSV"}]}],
            })
            self.assertEqual(server.send.await_args.args[0]["result"], {"answers": {"fmt": {"answers": ["CSV"]}}})
            await server.respond(2, "item/fileChange/requestApproval", {**current, "grantRoot": str(workspace.parent)})
            self.assertEqual(server.send.await_args.args[0]["result"], {"decision": "decline"})
            await server.respond(3, "item/fileChange/requestApproval", {**current, "grantRoot": str(workspace)})
            self.assertEqual(server.send.await_args.args[0]["result"], {"decision": "accept"})
            self.assertEqual(context.request.await_count, 2)

    async def test_resume_waits_only_for_writer_and_starts_one_turn_on_original_id(self):
        from fat_fish_worker.codex_app_server import AppServer

        thread = str(uuid4())
        for releases in (True, False):
            server = AppServer(None, Context(), Path.cwd())
            server.retry_delays = (0, 0, 0)
            known = {"thread": {"id": thread}}
            responses = [known, {"data": []}] + [EngineError("native_session_in_use") for _ in range(3)]
            responses += [known, {"turn": {"id": "one"}}] if releases else [EngineError("native_session_in_use")]
            server.call = AsyncMock(side_effect=responses)
            server.frame = AsyncMock(return_value={})

            async def finish(_):
                server.finished = "completed"
                server.text.append("fixture")

            server.observe = finish
            run = server.run("fixture", "model", "low", workspace_id="test", resume=thread, persistent=True)
            if releases:
                self.assertEqual((await run).session_id, thread)
            else:
                with self.assertRaisesRegex(EngineError, "native_session_in_use"):
                    await run
            methods = [call.args[0] for call in server.call.await_args_list]
            self.assertEqual(methods.count("turn/start"), int(releases))
            self.assertEqual(methods.count("thread/resume"), 4)
            self.assertTrue(all(call.args[1]["threadId"] == thread for call in server.call.await_args_list))

    async def test_codex_resume_distinguishes_existing_thread_writer_and_failed_rpc_stage(self):
        from fat_fish_worker.codex_app_server import AppServer

        thread = str(uuid4())
        known = {"thread": {"id": thread, "status": {"type": "notLoaded"}}}
        history = {"data": [{"status": "completed"}]}
        writer = {"code": -32600, "message": f"thread {thread} already has an active writer"}
        cases = (
            ([], {"code": -32600, "message": f"thread not found: {thread}"}, "native_session_missing"),
            ([], {"code": -32603}, "native_session_read_failed"),
            ([known], {"code": -32603}, "native_session_history_failed"),
            ([known, history], writer, "native_session_in_use"),
            ([known, history], {**writer, "message": "unknown internal error"}, "native_session_resume_failed"),
        )
        for prior, error, expected in cases:
            with self.subTest(expected=expected):
                server = AppServer(None, Context(), Path.cwd())
                server.retry_delays = ()
                server.send = AsyncMock()
                frames = [{"id": i, "result": value} for i, value in enumerate(prior, 1)]
                frames.append({"id": len(prior) + 1, "error": error})
                server.frame = AsyncMock(side_effect=frames)
                with self.assertRaisesRegex(EngineError, f"^{expected}$"):
                    await server.run("fixture", "model", "low", workspace_id="test", resume=thread, persistent=True)
                methods = [call.args[0]["method"] for call in server.send.await_args_list]
                self.assertEqual(methods, ["thread/read", "thread/turns/list", "thread/resume"][:len(frames)])

    async def test_dsh_desktop_uses_credential_code_only_for_failed_handoff(self):
        responses = iter((
            {"state": "failed", "code": "engine_credentials_missing"},
            {"state": "failed", "code": "untrusted_diagnostic"},
            {"state": "succeeded", "code": "engine_credentials_missing", "summary": "complete",
             "session_id": "ffa-work-" + Context.task_id},
        ))

        async def start(_request):
            return web.json_response(next(responses))

        app = web.Application()
        app.router.add_post("/v1/start", start)
        listener = web.AppRunner(app)
        await listener.setup()
        try:
            await web.TCPSite(listener, "127.0.0.1", 0).start()
            (_, port), = listener.addresses
            options = {"desktop": {"port": port, "app_verified": True}}
            with patch("fat_fish_worker.handoff.read_desktop_token", return_value="e" * 43):
                for expected in ("engine_credentials_missing", "agent_execution_failed"):
                    with self.assertRaisesRegex(EngineError, expected):
                        await run_desktop_dsh(options, Path.cwd(), "fixture", Context())
                result = await run_desktop_dsh(options, Path.cwd(), "fixture", Context())
                self.assertEqual(result.summary, "complete")
                self.assertTrue(result.can_continue)
        finally:
            await listener.cleanup()

    async def test_dsh_app_edit_uses_registered_workspace_and_revokes_scoped_copy(self):
        context = Context()
        context.request = AsyncMock(return_value=True)
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            original, editable = root / "original", root / "editable"
            original.mkdir()
            editable.mkdir()
            for workspace in (original, editable):
                (workspace / "answer.txt").write_bytes(b"before\n")
            broker = None
            tools = ProjectTools({}, {"edit_files": ["answer.txt"]}, editable, context, edit=True)

            async def start(request):
                nonlocal broker
                body = await request.json()
                self.assertEqual(body["cwd"], str(original))
                self.assertEqual(body["task_id"], context.task_id)
                self.assertNotIn(str(editable), json.dumps(body))
                broker = f"http://127.0.0.1:{body['edit']['port']}/mcp"
                token = body["edit"]["token"]
                async with ClientSession() as client:
                    async with client.post(broker, json={}) as denied:
                        self.assertEqual(denied.status, 403)
                    rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                        "name": "write_file", "arguments": {"file": "answer.txt", "content": "after\n",
                            "expected_sha256": hashlib.sha256(b"before\n").hexdigest()},
                    }}
                    async with client.post(broker, json=rpc, headers={"Authorization": "Bearer " + token}) as response:
                        self.assertNotIn("isError", (await response.json())["result"])
                return web.json_response({"state": "succeeded", "summary": "staged",
                                          "session_id": "ffa-work-" + context.task_id})

            app = web.Application()
            app.router.add_post("/v1/start", start)
            listener = web.AppRunner(app)
            await listener.setup()
            try:
                await web.TCPSite(listener, "127.0.0.1", 0).start()
                (_, port), = listener.addresses
                options = {"desktop": {"port": port, "app_verified": True}}
                with patch("fat_fish_worker.handoff.read_desktop_token", return_value="e" * 43):
                    result = await run_dsh(options, editable, "Edit answer.txt", "app", context, root,
                                           tools=tools, app_workspace=original)
                self.assertTrue(result.can_continue)
                self.assertEqual(result.tool_receipts[0]["target"], "answer.txt")
                self.assertEqual((original / "answer.txt").read_bytes(), b"before\n")
                self.assertEqual((editable / "answer.txt").read_bytes(), b"after\n")
                context.request.assert_awaited_once()
                async with ClientSession() as client:
                    from aiohttp import ClientConnectorError
                    with self.assertRaises(ClientConnectorError):
                        await client.post(broker, json={})
            finally:
                await listener.cleanup()

    async def test_dsh_question_is_bound_to_session_and_returns_selected_label(self):
        context = Context()
        context.request = AsyncMock(return_value="2")
        relay = ModelRelay("synthetic", "deepseek-flash", context, permitted={"ask_user_question"})
        session = DshSession(None, relay, context.task_id, context)
        question = {"sessionId": "other-session", "requestId": str(uuid4()), "questions": [{
            "id": "choice", "question": "Choose a format", "options": [{"label": "Markdown"}, {"label": "CSV"}],
        }]}
        self.assertEqual(await session._question(question), {"cancelled": True})
        context.request.assert_not_awaited()
        question["sessionId"] = session.session
        self.assertEqual(await session._question(question), {"answers": [{"id": "choice", "selected": ["CSV"]}]})
        self.assertIn("2. CSV", context.request.await_args.args[1]["prompt"])

    async def test_dsh_write_checks_scope_approval_and_exact_current_bytes(self):
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            path = root / "sample.txt"
            path.write_bytes(b"before\n")
            context = Context()
            context.request = AsyncMock(return_value=False)
            tools = ProjectTools({}, {"edit_files": ["sample.txt"]}, root, context, edit=True)
            before = json.loads(await tools.invoke("read_file", {"file": "sample.txt"}))["sha256"]
            requested = {"file": "sample.txt", "expected_sha256": before, "content": "after\n"}
            with self.assertRaisesRegex(EngineError, "invalid_argument"):
                await tools.invoke("write_file", {**requested, "file": "other.txt"})
            context.request.assert_not_awaited()
            with self.assertRaisesRegex(EngineError, "approval_denied"):
                await tools.invoke("write_file", requested)
            self.assertEqual(path.read_bytes(), b"before\n")

            async def approve_but_change(state, payload):
                self.assertEqual(state, "waiting_approval")
                self.assertEqual(payload["action"]["before_sha256"], before)
                path.write_bytes(b"changed while pending\n")
                return True

            context.request = approve_but_change
            with self.assertRaisesRegex(EngineError, "target_changed"):
                await tools.invoke("write_file", requested)
            self.assertEqual(path.read_bytes(), b"changed while pending\n")

            context.request = AsyncMock(return_value=False)
            full = ProjectTools({}, {"edit_files": ["sample.txt"]}, root, context,
                                edit=True, review_edits=False)
            with self.assertRaisesRegex(EngineError, "target_changed"):
                await full.invoke("write_file", requested)
            current = json.loads(await full.invoke("read_file", {"file": "sample.txt"}))["sha256"]
            await full.invoke("write_file", {**requested, "expected_sha256": current})
            context.request.assert_not_awaited()
            self.assertEqual(path.read_bytes(), b"after\n")

    def test_dsh_worker_reads_local_credential_file_per_request(self):
        from fat_fish_worker.dsh import background_api_key
        from fat_fish_worker.engines import process_environment

        with TemporaryDirectory() as folder, patch.dict("os.environ", {"FFA_WORK_DEEPSEEK_API_KEY": "legacy"}):
            self.assertEqual(background_api_key({}), "legacy")
            self.assertNotIn("FFA_WORK_DEEPSEEK_API_KEY", process_environment())
            path = Path(folder) / "credential"
            options = {"api_key_file": str(path)}
            with self.assertRaisesRegex(EngineError, "dsh_api_key_missing"):
                background_api_key(options)
            for value in ("first", "rotation"):
                path.write_text(value + "\n", encoding="utf-8-sig")
                self.assertEqual(background_api_key(options), value)
            for bad in ("", "mixed\nlines", "x" * 4097):
                path.write_text(bad, encoding="utf8")
                with self.assertRaisesRegex(EngineError, "dsh_api_key_missing"):
                    background_api_key(options)

    async def test_dsh_worker_rejected_credential_is_not_desktop_login(self):
        relay = ModelRelay("fixture", "deepseek-flash", Context(), send=lambda *_: (401, b"{}"))
        body = {"model": "deepseek-flash", "stream": True, "messages": [{"role": "user", "content": "test"}]}
        with self.assertRaisesRegex(EngineError, "dsh_api_key_rejected"):
            await relay.handle({"method": "worker/model", "id": "worker-model:1", "params": {"body": json.dumps(body)}})

    async def test_relay_rejects_tool_or_wrong_identity_and_revocation(self):
        context = Context()
        outbound = []

        def send(body, key):
            outbound.append((body, key))
            return 200, b"event: stop\n"

        relay = ModelRelay("sample-key", "deepseek-flash", context, send=send)
        request = {"model": "deepseek-flash", "stream": True,
                   "messages": [{"role": "user", "content": "test"}]}

        def frame(ident, body):
            return {"method": "worker/model", "id": ident, "params": {"body": json.dumps(body)}}

        with self.assertRaises(EngineError):
            await relay.handle(frame("worker-model:2", request))
        with self.assertRaises(EngineError):
            await relay.handle(frame("worker-model:1", {**request, "tools": [{}]}))
        envelope = frame("worker-model:1", {**request, "max_tokens": 8192})
        result = await relay.handle(envelope)
        self.assertEqual(result["status"], 200)
        self.assertEqual(outbound[0][0], envelope["params"]["body"].encode())
        context.allowed = False
        with self.assertRaises(EngineError):
            await relay.handle(frame("worker-model:2", request))
        self.assertEqual(len(outbound), 1)

    @skipUnless(shutil.which("node"), "Node runtime needed for SDK bridge")
    async def test_dsh_bridge_forwards_full_native_body_past_nine_requests(self):
        from fat_fish_worker import dsh
        bridge = Path(dsh.__file__).with_name("dsh_model_bridge.cjs")
        # Use the real preload bridge with a fake SDK and a local model responder.
        script = r"""
        (async () => {
          for (let i = 1; i <= 16; i++) {
            const messages = Array.from({length: 31}, () => ({role: "user", content: "message"}));
            messages.push({role: "user", content: i === 10 ? "长".repeat(400000) : "latest"});
            const body = JSON.stringify({model: "deepseek-flash", stream: true, messages,
              max_tokens: 23456, thinking: {type: "enabled"}, metadata: {user_id: "fixture"}});
            const response = await fetch("https://worker-model.invalid/anthropic/v1/messages", {
              method: "POST", body, headers: {"content-type": "application/json"}});
            if (await response.text() !== String(i)) throw new Error("mismatch");
          }
          process.stdout.write(JSON.stringify({jsonrpc: "2.0", id: 1, result: {ok: true}}) + "\n");
        })();
        """
        context = Context()
        requests = []

        def send(body, key):
            requests.append(json.loads(body))
            return 200, str(len(requests)).encode()

        relay = ModelRelay("synthetic", "deepseek-flash", context, send)
        process = await asyncio.create_subprocess_exec(
            shutil.which("node"), "--require", str(bridge), "-e", script,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, limit=dsh._FRAME_BYTES,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            session = DshSession(process, relay, context.task_id, context)
            async with asyncio.timeout(20):
                self.assertEqual(await session.call("session/wait", {}), {"ok": True})
        finally:
            process.stdin.close()
            if process.returncode is None:
                process.kill()
            await process.wait()
        self.assertEqual(len(requests), 16)
        self.assertEqual(requests[9]["messages"][-1]["content"], "长" * 400000)
        self.assertEqual(requests[9]["max_tokens"], 23456)
        self.assertEqual(requests[9]["metadata"], {"user_id": "fixture"})

    async def test_dsh_long_session_consumes_events_without_retaining_history(self):
        context = Context()
        relay = ModelRelay("fixture", "deepseek-flash", context, permitted={"cua_run_code"})
        process = SimpleNamespace(stdin=Mock(drain=AsyncMock()), stdout=Mock())
        session = DshSession(process, relay, context.task_id, context)

        def frames():
            def reply(i, **result):
                return {"id": i, "result": result}

            def event(kind, **data):
                return {"method": "session.event", "params": {"sessionId": session.session,
                        "event": {"type": kind, "data": data}}}

            yield reply(1, serverInfo={"name": "deepseek-harness-sdk-runtime"})
            yield event("turn/start", turn=1)
            yield event("user/message", id="m1")
            yield reply(2, messageId="m1")
            for _ in range(300):
                yield event("tool/result", turn=1)
            yield event("assistant/message", turn=1, message={"content": [{"type": "text", "text": "done"}]})
            yield event("turn/end", turn=1, reason={"kind": "completed"})
            yield reply(3)
            yield reply(4)

        process.stdout.readline = AsyncMock(side_effect=(
            json.dumps({"jsonrpc": "2.0", **frame}).encode() for frame in frames()))
        self.assertEqual((await session.run(".", "test", "deepseek-flash")).summary, "done")
        self.assertEqual(session.events, [])

    async def test_unavailable_computer_use_prevents_execution(self):
        class FakeProvider:
            atomic_window_binding = True
            semantic_window_actions = True
            execute_bound = AsyncMock()

        provider = FakeProvider()
        window = WindowIdentity(1, 2, 3, Path("visible.exe"), 4)
        gate = ComputerUse(provider, resolve=AsyncMock(return_value=window), approved=lambda *_: False)
        with self.assertRaises(EngineError):
            await gate.execute(window, "click", {}, Context())
        provider.execute_bound.assert_not_awaited()
        with TemporaryDirectory() as folder:
            engines = Engines({"dsh": {"enabled": True, "workspaces": {"scratch": folder}}}, folder)
            with self.assertRaisesRegex(EngineError, "computer_use_unavailable"):
                await engines.run({"engine": "dsh", "goal": "prompt", "workspace_id": "scratch",
                                   "computer_use": True}, Context())

    async def test_computer_use_full_requires_owner_and_exact_local_window_policy(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            window = {"executable": "fixture.exe", "title": "Fixture", "approval_mode": "full"}
            config = {"computer_windows": {"editor": window}}
            options = {"dsh": {"enabled": True, "workspaces": {"demo": folder},
                               "workspace_tools": {"demo": {"computer_window": "editor"}}}}
            request = {"engine": "dsh", "workspace_id": "demo", "goal": "fixture",
                       "computer_use": True, "window_alias": "editor"}
            engines = Engines(options, root, worker_config=config)
            context = Context()
            context.request = AsyncMock(return_value=True)
            context.publish = AsyncMock(return_value={"artifact_id": "fixture"})
            identity = (100, 200, 300, 400)
            command = {"action": "click", "arguments": {"id": "button"}}

            async def run(_options, _cwd, _goal, _mode, _context, _state, *, tools):
                await tools.invoke("computer_action", command)
                return EngineResult("finished", "fixture-session")

            with patch("fat_fish_worker.native_cua.bind_window", return_value=identity) as bind, patch(
                    "fat_fish_worker.native_cua.execute_registered", new_callable=AsyncMock) as execute, patch(
                    "fat_fish_worker.dsh.run_dsh", side_effect=run) as dsh:
                execute.return_value = {"done": True}
                await engines.run(request, context)
                context.request.assert_awaited_once_with("waiting_approval", {
                    "prompt": "批准在已登记窗口「editor」执行此操作吗？",
                    "action": {"tool": "computer_action", "window": "editor", **command},
                })
                execute.assert_awaited_once_with(window, "click", {"id": "button"}, context,
                                                 expected_window=identity)

                for local_mode, role in ((None, "owner"), ("review", "owner"), ("full", "global_admin")):
                    with self.subTest(local_mode=local_mode, role=role):
                        context.role = role
                        if local_mode is None:
                            window.pop("approval_mode", None)
                        else:
                            window["approval_mode"] = local_mode
                        bind.reset_mock()
                        dsh.reset_mock()
                        with self.assertRaisesRegex(EngineError, "permission_denied"):
                            await engines.run({**request, "approval_mode": "full"}, context)
                        bind.assert_not_called()
                        dsh.assert_not_awaited()

                context.role = "owner"
                context.request.reset_mock()
                execute.reset_mock()
                await engines.run({**request, "approval_mode": "full"}, context)
                context.request.assert_not_awaited()
                execute.assert_awaited_once_with(window, "click", {"id": "button"}, context,
                                                 expected_window=identity)

    async def test_computer_use_full_still_checks_liveness_and_bound_window(self):
        window = {"executable": "fixture.exe", "title": "Fixture", "approval_mode": "full"}
        context = Context()
        context.request = AsyncMock(return_value=True)
        context.live = Mock(return_value=True)
        identity = (100, 200, 300, 400)
        command = {"action": "click", "arguments": {"id": "button"}}
        with patch("fat_fish_worker.native_cua.bind_window", return_value=identity) as bind, patch(
                "fat_fish_worker.native_cua.run_process", new_callable=AsyncMock) as process:
            tools = ProjectTools({"computer_windows": {"editor": window}}, {"computer_window": "editor"},
                                 Path.cwd(), context, desktop=True, desktop_approval="full")
            context.live.return_value = False
            with self.assertRaisesRegex(EngineError, "permission_denied"):
                await tools.invoke("computer_action", command)
            context.live.return_value = True
            with self.assertRaisesRegex(EngineError, "invalid_argument"):
                await tools.invoke("computer_action", {"action": "click_screen", "arguments": {"x": 5}})
            bind.return_value = (101, *identity[1:])
            with self.assertRaisesRegex(EngineError, "target_changed"):
                await tools.invoke("computer_action", command)
            context.request.assert_not_awaited()
            process.assert_not_awaited()

    async def test_edit_report_drops_tool_verification_and_ordinary_final_text_stays_exact(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = root / "state"
            state.mkdir()
            original = root / "original"
            original.mkdir()
            summary = "调整了测试逻辑（SHA-256: 0deedabc）。新 SHA-256: 1deedabc。验证通过。\n"
            expected = EngineResult(summary, "session", model="gpt-6.2-sol", effort="medium")
            options = {"codex": {"enabled": True, "workspaces": {"demo": str(original)}}}
            engines = Engines(options, state)
            context = Context()
            reports = []

            async def publish(path, filename):
                self.assertEqual(filename, "agent-reply.md")
                reports.append(path.read_bytes())
                return {"artifact_id": "fixture"}

            context.publish = publish
            request = {"engine": "codex", "goal": "fixture", "workspace_id": "demo"}
            with patch("fat_fish_worker.workspace_edit.run_isolated_edit", return_value=(expected, "f" * 40, b"")), patch(
                    "fat_fish_worker.codex.run_codex", return_value=expected):
                edit = await engines.run({**request, "edit_workspace": True}, context)
                ordinary = await engines.run(request, context)
            self.assertTrue(edit["edit_workspace"])
            self.assertNotIn("edit_workspace", ordinary)
            self.assertEqual(edit["summary"], summary)
            self.assertNotIn("model", edit)
            self.assertNotIn("effort", ordinary)
            metadata = "\n---\n\n- 模型 `gpt-6.2-sol`\n- 思考强度 `medium`\n"
            self.assertEqual(reports, [("调整了测试逻辑。\n" + metadata).encode("utf-8"),
                                       (summary + metadata).encode("utf-8")])

    @skipUnless(shutil.which("git"), "requires Git to verify the generated patch")
    async def test_isolated_edit_exports_patch_for_the_unchanged_original(self):
        with TemporaryDirectory() as folder:
            state = Path(folder) / "state"
            state.mkdir()
            repo = Path(folder) / "original"
            repo.mkdir()
            git = shutil.which("git")

            def command(*parts, **kwargs):
                return subprocess.run([git, "-C", str(repo), *parts], check=True, capture_output=True, **kwargs)

            command("init", "--template=")
            original = repo / "code.txt"
            original.write_bytes(b"original\n")
            command("add", "code.txt")
            command("-c", "user.name=Worker Fixture", "-c", "user.email=fixture@example.invalid",
                    "-c", "commit.gpgsign=false", "commit", "-m", "fixture")
            base = command("rev-parse", "HEAD").stdout.decode().strip()

            async def edit(_options, working, _goal, mode, _ctx, _state, *, edit):
                self.assertTrue(edit)
                self.assertIn(mode, {"background", "app"})
                self.assertNotEqual(working, repo)
                self.assertFalse((working / ".git").exists())
                (working / "code.txt").write_bytes(b"changed\n")
                (working / "new.txt").write_bytes(b"created\n")
                return EngineResult("edited fixture", "record", can_continue=mode == "app")

            async def publish(source, filename):
                data = source.read_bytes()
                if filename == "workspace.patch":
                    command("apply", "--check", "-", input=data)
                else:
                    self.assertEqual("agent-reply.md", filename)
                    self.assertEqual(b"edited fixture", data)
                return {"artifact_id": f"fixture-{filename}", "sha256": hashlib.sha256(data).hexdigest()}

            cfg = {"git": git, "workspaces": {"fixture": str(repo)}, "engines": {"codex": {
                "enabled": True, "workspaces": {"fixture": str(repo)}, "edit_workspaces": ["fixture"],
            }}}
            ctx = Context()
            ctx.publish = publish
            with patch("fat_fish_worker.codex.run_codex", edit):
                result = await load_engines(cfg, state).run({"engine": "codex", "goal": "Change fixture",
                         "workspace_id": "fixture", "edit_workspace": True}, ctx)
            self.assertEqual(result["patch"], {"workspace_id": "fixture", "base_commit": base,
                "artifact_id": result["artifact"]["artifact_id"], "sha256": result["artifact"]["sha256"]})
            self.assertNotEqual(result["artifact"]["artifact_id"], result["public_report"]["artifact_id"])
            self.assertEqual(original.read_bytes(), b"original\n")
            self.assertFalse((repo / "new.txt").exists())
            self.assertEqual(command("status", "--porcelain").stdout, b"")

            with patch("fat_fish_worker.codex.run_codex", edit):
                handoff = await load_engines(cfg, state).run({"engine": "codex", "goal": "Change fixture",
                              "workspace_id": "fixture", "edit_workspace": True, "mode": "app"}, ctx)
            self.assertEqual(handoff["native_session_id"], "record")
            retained = state / "app-workspaces" / ctx.task_id / "editable"
            self.assertEqual((retained / "code.txt").read_bytes(), b"changed\n")
            self.assertEqual(original.read_bytes(), b"original\n")

            cfg["workspaces"]["fixture"] = {"root": str(repo), "approval_mode": "full"}
            ctx.runtime = SimpleNamespace(artifacts=Artifacts(state / "artifacts"))

            async def preserve_patch(source, filename):
                return ctx.runtime.artifacts.publish(source, filename)

            ctx.publish = preserve_patch
            request = {"engine": "codex", "goal": "Change fixture", "workspace_id": "fixture", "edit_workspace": True}
            full = load_engines(cfg, state)
            with patch("fat_fish_worker.codex.run_codex", edit):
                ctx.role = "global_admin"
                with self.assertRaisesRegex(EngineError, "permission_denied"):
                    await full.run(request, ctx)
                ctx.role = "owner"
                applied = await full.run(request, ctx)
            self.assertTrue(applied["applied"])
            self.assertEqual(original.read_bytes(), b"changed\n")
            self.assertEqual((repo / "new.txt").read_bytes(), b"created\n")
            self.assertTrue(ctx.runtime.artifacts.path(applied["patch"]["artifact_id"]).exists())
