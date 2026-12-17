import unittest

from fat_fish.agents.bili_whale import comment_result


class BiliWhaleReceiptTests(unittest.TestCase):
    def test_receipt_requires_independent_body_parent_and_visibility(self):
        target = "BV1FAke00000"
        args = dict(go=True, exit_code=0, target=target, account="42", checked_at=100,
                    message="approved body", root="1000", parent="1001")
        response = {"code": 0, "data": {"rpid_str": "1002"}}
        evidence = {"target": target, "account": "42", "reply": "1002", "root": "1000",
                    "parent": "1001", "message": "approved body", "public": True}
        result = comment_result(response, **args, verified_reply=evidence)
        self.assertTrue(result.succeeded)
        self.assertNotIn("approved body", result.evidence)

        for field, mismatch in (("message", "other"), ("root", "999"), ("parent", "999"),
                                ("account", "other"), ("public", False)):
            with self.subTest(field=field), self.assertRaises(ValueError):
                comment_result(response, **args, verified_reply={**evidence, field: mismatch})

    def test_fixed_tool_exit_cannot_continue_to_downstream_code(self):
        import json
        import os
        from pathlib import Path
        import shutil
        import subprocess
        import tempfile

        node = shutil.which("node")
        if node is None:
            self.skipTest("Node is unavailable")
        bridge_root = Path(__file__).resolve().parents[1] / "src/fat_fish/external_platform"
        for kind, envelope in (
            ("dynamic", {"method": "publication/submit", "params": {"body": "fixtures only"}}),
            ("comment", {"method": "comment/submit", "params": {"target": "https://www.bilibili.com/opus/55",
                          "oid": "88", "type": 11, "body": "fixtures only", "root": None, "parent": None}}),
        ):
            with self.subTest(tool=kind), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                script = root / "commands" / (kind + ".mjs")
                script.parent.mkdir()
                marker = root / "after-exit"
                script.write_text(
                    "import { writeFileSync } from 'node:fs'\nprocess.exit(3)\n"
                    "writeFileSync(" + json.dumps(str(marker)) + ", 'continued')\n",
                    encoding="utf-8",
                )
                (root / "lib").mkdir()
                (root / "lib" / "json-exact.mjs").write_text("export const exactJson = r => r.json()\n")
                payload = {"jsonrpc": "2.0", "id": 1, **envelope}
                result = subprocess.run(
                    [node, str(bridge_root / f"bili_{kind}_post.mjs"), str(root), "42"],
                    input=json.dumps(payload) + "\n", text=True, capture_output=True, timeout=10,
                    env={name: val for name, val in os.environ.items()
                         if name.upper() in {"PATH", "SYSTEMROOT", "WINDIR"}},
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout)["result"],
                                 {"status": "not_submitted", "reason": "profile_of_tool"})
                self.assertFalse(marker.exists())

    def test_delegated_reply_uses_core_policy_without_modifying_native_settings(self):
        import json
        from pathlib import Path
        import shutil
        import subprocess
        import tempfile

        node = shutil.which("node")
        if node is None:
            self.skipTest("Node is unavailable")
        bridge = Path(__file__).resolve().parents[1] / "src/fat_fish/external_platform/bili_comment_post.mjs"
        with tempfile.TemporaryDirectory() as folder:
            tools = Path(folder)
            (tools / "lib").mkdir()
            (tools / "commands").mkdir()
            original = '{"listen":{"oncePerPerson":true,"dm":true},"risk":{"writeDaily":9}}'
            config = tools / "tool-config.json"
            config.write_text(original, encoding="utf-8")
            history = tools / "replied.json"
            history.write_text('{"byUid":{"44":[{"previous":true}]}}', encoding="utf-8")
            (tools / "lib/config.mjs").write_text("""
import { readFileSync } from 'node:fs'
const settings = JSON.parse(readFileSync(new URL('../tool-config.json', import.meta.url)))
export const config = () => settings
""", encoding="utf-8")
            (tools / "lib/json-exact.mjs").write_text("export const exactJson = r => r.json()\n", encoding="utf-8")
            command = tools / "commands/comment.mjs"
            command.write_text("""
import { readFileSync } from 'node:fs'
import { config } from '../lib/config.mjs'
const history = JSON.parse(readFileSync(new URL('../replied.json', import.meta.url)))
const opts = config()
if (opts.listen.oncePerPerson && history.byUid['44'].length) process.exit(2)
if (opts.listen.dm !== true || opts.risk.writeDaily !== 9) process.exit(2)
const arg = name => process.argv[process.argv.indexOf('--' + name) + 1]
const csrf = '1234567890abcdef1234567890abcdef'
const headers = {cookie: 'bili_jct=' + csrf}
await fetch('https://api.bilibili.com/x/web-interface/nav', {headers})
const body = new URLSearchParams({type: arg('type'), oid: arg('oid'), message: arg('message'), plat: '1',
    csrf, root: arg('root'), parent: arg('parent')}).toString()
await fetch('https://api.bilibili.com/x/v2/reply/add', {method: 'POST', headers, body})
""", encoding="utf-8")
            bare = subprocess.run([node, str(command)], capture_output=True, timeout=10)
            self.assertEqual(bare.returncode, 2)
            preflight = tools / "transport.mjs"
            preflight.write_text("""
globalThis.fetch = async (url, options) => {
  const endpoint = new URL(url)
  if (endpoint.pathname === '/x/web-interface/nav')
    return Response.json({code: 0, data: {isLogin: true, mid: 42}})
  const body = new URLSearchParams(options.body)
  if (endpoint.pathname !== '/x/v2/reply/add' || body.get('root') !== '28' || body.get('parent') !== '28')
    throw new Error('Incorrect top-level reply coordinates')
  console.warn('mock POST')
  return Response.json({code: 0, data: {rpid_str: '60'}})
}
""", encoding="utf-8")
            request = {"jsonrpc": "2.0", "id": 1, "method": "comment/submit", "params": {
                "target": "https://www.bilibili.com/video/BV11TCgz8EFb", "oid": "5678", "type": 1,
                "body": "fixture reply", "root": "28", "parent": "28",
            }}
            for allowed in (False, True):
                with self.subTest(allowed=allowed):
                    decision = {"jsonrpc": "2.0", "id": "authorize", "result": allowed}
                    process = subprocess.run([node, "--import", preflight.as_uri(), str(bridge), str(tools), "42"],
                                             input=json.dumps(request) + "\n" + json.dumps(decision) + "\n",
                                             text=True, capture_output=True, timeout=12)
                    self.assertEqual(process.returncode, 0, process.stderr)
                    authorize, receipt = [json.loads(line) for line in process.stdout.splitlines()]
                    self.assertEqual((authorize["method"], authorize["params"]), ("comment/authorize", {"uid": "42"}))
                    expected = {"id": "60"} if allowed else {"status": "not_submitted", "reason": "preflight"}
                    self.assertEqual(receipt["result"], expected)
                    self.assertEqual("mock POST" in process.stderr, allowed)
            self.assertEqual(config.read_text(encoding="utf-8"), original)
            self.assertEqual(json.loads(history.read_text(encoding="utf-8")), {"byUid": {"44": [{"previous": True}]}})

    def test_dynamic_submission_accepts_exact_native_id_and_rejects_conflicting_alias(self):
        import json
        import os
        from pathlib import Path
        import shutil
        import subprocess
        import tempfile

        node = shutil.which("node")
        if node is None:
            self.skipTest("Node is unavailable")
        bridge = Path(__file__).resolve().parents[1] / "src/fat_fish/external_platform/bili_dynamic_post.mjs"
        request = {"jsonrpc": "2.0", "id": 1, "method": "publication/submit", "params": {"body": "fixture"}}
        approval = {"jsonrpc": "2.0", "id": "authorize", "result": True}
        command = """
const csrf = '1234567890abcdef1234567890abcdef'
const headers = {cookie: 'bili_jct=' + csrf}
await fetch('https://api.bilibili.com/x/web-interface/nav', {headers})
await fetch('https://api.bilibili.com/x/dynamic/feed/create/dyn', {method: 'POST', headers,
  body: JSON.stringify({csrf, dyn_req: {scene: 1, meta: {}, content: {contents: [
    {type: 1, raw_text: 'fixture', biz_id: ''},
  ]}}})})
"""
        for outcome in ("accepted", "conflict", "limited"):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                (root / "lib").mkdir()
                (root / "commands").mkdir()
                (root / "commands/dynamic.mjs").write_text(command, encoding="utf-8")
                (root / "lib/bili-api.mjs").write_text(
                    "export const signWbi = ({csrf}) => 'csrf=' + csrf + '&wts=10&w_rid=' + 'a'.repeat(32)",
                    encoding="utf-8",
                )
                (root / "lib/json-exact.mjs").write_text(
                    "export async function exactJson(response) { return JSON.parse("
                    "(await response.text()).replace('1234567890123456789', '\"1234567890123456789\"')) }",
                    encoding="utf-8",
                )
                preflight = root / "preflight.mjs"
                fields = '"dyn_id":1234567890123456789'
                if outcome == "conflict":
                    fields += ',"dyn_id_str":"1234567890123456788"'
                body = "Rate limited" if outcome == "limited" else '{"code":0,"data":{' + fields + "}}"
                status = 429 if outcome == "limited" else 200
                preflight.write_text(
                    "globalThis.fetch = async (url, options) => { const endpoint = new URL(url); "
                    "if (endpoint.pathname.endsWith('/nav')) "
                    "return Response.json({code:0,data:{isLogin:true,mid:42}}); "
                    "if (endpoint.searchParams.get('csrf') !== '1234567890abcdef1234567890abcdef' "
                    "|| endpoint.searchParams.get('wts') !== '10' || JSON.parse(options.body).csrf !== undefined "
                    "|| JSON.parse(options.body).dyn_req.content.contents[0].raw_text !== 'fixture') "
                    "throw new Error('CSRF request contract mismatch'); "
                    "return new Response(" + json.dumps(body) + ", {status:" + str(status) + "}) }",
                    encoding="utf-8",
                )
                process = subprocess.run([node, "--import", preflight.as_uri(), str(bridge), str(root), "42"],
                    input=json.dumps(request) + "\n" + json.dumps(approval) + "\n",
                    text=True, capture_output=True, timeout=12,
                    env={name: value for name, value in os.environ.items()
                         if name.upper() in {"PATH", "SYSTEMROOT", "WINDIR"}})
                frames = [json.loads(line) for line in process.stdout.splitlines()]
                self.assertEqual(frames[0]["method"], "publication/authorize")
                self.assertEqual(process.returncode, 0, process.stderr)
                if outcome == "accepted":
                    self.assertEqual(frames[1]["result"], {"id": "1234567890123456789"})
                else:
                    code = None if outcome == "limited" else 0
                    self.assertEqual(frames[1]["result"],
                                     {"status": "unknown", "platform": {"http": status, "code": code}})

    def test_code_zero_without_read_back_remains_unconfirmed(self):
        with self.assertRaises(ValueError):
            comment_result({"code": 0, "data": {"rpid_str": "1002"}}, go=True, exit_code=0,
                           target="BV1FAke00000", account="42", checked_at=100, message="body")


    def test_manual_publication_replaces_approval_and_never_replays_claim(self):
        import sqlite3
        import tempfile
        from pathlib import Path
        from fat_fish.external_platform.publication import PublicationStore

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "publication.db"
            ledger = PublicationStore(path, clock=lambda: 10)
            first, old_digest = ledger.save("owner", "op", {"body": "first"}, previous_version=0)
            self.assertTrue(ledger.previewed("owner", "op", first, old_digest))
            self.assertTrue(ledger.approve("owner", "op", first, old_digest, "event-1", expires=20))
            second, digest = ledger.save("owner", "op", {"body": "revised"}, previous_version=first)
            self.assertIsNone(ledger.claim("owner", "op", first, old_digest, authorize=lambda: True))
            self.assertTrue(ledger.previewed("owner", "op", second, digest))
            with self.assertRaises(sqlite3.IntegrityError):
                ledger.approve("owner", "op", second, digest, "event-1", expires=20)
            self.assertTrue(ledger.approve("owner", "op", second, digest, "event-2", expires=20))
            with self.assertRaises(PermissionError):
                ledger.claim("owner", "op", second, digest, authorize=lambda: False)
            self.assertEqual(ledger.claim("owner", "op", second, digest, authorize=lambda: True),
                             {"body": "revised"})
            restarted = PublicationStore(path, clock=lambda: 11)
            self.assertIsNone(restarted.claim("owner", "op", second, digest, authorize=lambda: True))
            self.assertFalse(restarted.settle("other", "op", second, digest, succeeded=True, evidence="receipt"))
            self.assertTrue(restarted.settle("owner", "op", second, digest, succeeded=True, evidence="receipt"))

    def test_daily_grant_is_scoped_and_unknown_blocks_even_after_midnight(self):
        import tempfile
        from pathlib import Path
        from fat_fish.external_platform.publication import PublicationStore

        now = [86399]
        payload = {"body": "public summary"}
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "publication.db"
            ledger = PublicationStore(path, clock=lambda: now[0])

            def claim(operation, revision=1, scope="public", verify=lambda *_: True):
                return ledger.claim_daily("owner", operation, payload, revision=revision,
                                          scope=scope, verify=verify)

            self.assertIsNone(claim("disabled"))
            with self.assertRaises(PermissionError):
                ledger.configure_daily("owner", authorize_owner=lambda: False)
            self.assertEqual(ledger.configure_daily("owner", authorize_owner=lambda: True,
                                                    timezone="UTC", scopes=["public"], expires=200000), 1)
            self.assertIsNone(claim("private", scope="private"))
            self.assertIsNone(claim("no-evidence", verify=lambda *_: False))
            version, digest = claim("one")
            ledger = PublicationStore(path, clock=lambda: now[0])
            self.assertIsNone(claim("two"))
            now[0] += 2
            self.assertIsNone(claim("two"))
            self.assertTrue(ledger.settle("owner", "one", version, digest, succeeded=True, evidence="verified"))
            self.assertIsNone(claim("one"))
            second_version, second_digest = claim("two")
            self.assertTrue(ledger.settle("owner", "two", second_version, second_digest,
                                          succeeded=True, evidence="verified"))
            self.assertIsNone(claim("three"))
            self.assertEqual(ledger.configure_daily("owner", authorize_owner=lambda: True), 2)
            self.assertIsNone(claim("three", revision=2))

    def test_dynamic_readback_binds_public_author_time_and_exact_text(self):
        from copy import deepcopy
        from fat_fish.agents.bili_whale import verified_text_dynamic

        args = dict(dynamic_id="100", account="42", body="confirmed body", anonymous=True,
                    submitted_at=90, checked_at=110)
        detail = {"code": 0, "data": {"item": {"id_str": "100", "type": "DYNAMIC_TYPE_WORD", "modules": {
            "module_author": {"mid": 42, "pub_ts": "100"},
            "module_dynamic": {"desc": {"text": "confirmed body"}, "major": None},
        }}}}
        verified = verified_text_dynamic(detail, **args)
        self.assertTrue(verified.succeeded)
        self.assertNotIn("confirmed body", verified.evidence)
        for change in ({"anonymous": False}, {"dynamic_id": "101"}, {"account": "43"},
                       {"body": "other"}, {"submitted_at": 101}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                verified_text_dynamic(detail, **{**args, **change})
        unreadable = deepcopy(detail)
        unreadable["data"]["item"]["modules"]["module_dynamic"]["major"] = {"type": "MAJOR_TYPE_DRAW"}
        with self.assertRaises(ValueError):
            verified_text_dynamic(unreadable, **args)

    def test_dispatch_persists_id_before_failed_readback_and_reconciles_without_post(self):
        import asyncio
        import tempfile
        from pathlib import Path
        from unittest.mock import AsyncMock
        from fat_fish.external_platform.publication import PublicationStore
        from fat_fish.external_platform.text_publication import TextPublication

        async def exercise(path):
            store = PublicationStore(path, clock=lambda: 100)
            version, digest = store.save("owner", "draft", {"body": "body", "audience": "public", "media": []},
                                         previous_version=0)
            store.previewed("owner", "draft", version, digest)
            store.approve("owner", "draft", version, digest, "event", expires=110)

            async def post(text, check):
                self.assertEqual(text, "body")
                check("42")
                return "111"

            submit = AsyncMock(side_effect=post)
            read = AsyncMock(side_effect=TimeoutError())
            service = TextPublication(store, submit, read, "42")
            args = ("owner", "draft", version, digest)
            self.assertEqual(await service.dispatch_manual(*args, authorize=lambda: True), "unknown")
            self.assertEqual(await service.dispatch_manual(*args, authorize=lambda: True), "not_claimed")
            self.assertEqual(submit.await_count, 1)
            read.side_effect = None
            read.return_value = {"code": 0, "data": {"item": {
                "id_str": "111", "type": "DYNAMIC_TYPE_WORD", "modules": {
                    "module_author": {"mid": 42, "pub_ts": "100"},
                    "module_dynamic": {"desc": {"text": "body"}},
                },
            }}}
            restarted = TextPublication(PublicationStore(path, clock=lambda: 105), submit, read, "42")
            self.assertIsNone(store.verified_submission(*args))
            self.assertEqual(await restarted.reconcile(*args, authorize=lambda: True), "succeeded")
            self.assertEqual(restarted.ledger.verified_submission(*args)[1:], ("111", "42", 100))
            self.assertIsNone(restarted.ledger.verified_submission("other", *args[1:]))
            self.assertEqual(submit.await_count, 1)

        with tempfile.TemporaryDirectory() as root:
            asyncio.run(exercise(Path(root) / "operations.db"))

    def test_raw_detail_adapter_uses_fresh_uncredentialed_environment(self):
        import asyncio
        import json
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch
        from fat_fish.external_platform.bili_dynamic_detail import WhalePublicDynamicReader

        with tempfile.TemporaryDirectory() as root:
            tools = Path(root) / "tools"
            script = tools / "verify" / "dynamic-inspect.mjs"
            script.parent.mkdir(parents=True)
            script.touch()
            reader = WhalePublicDynamicReader(tools)
            evidence = {"code": 0, "data": {"item": {"id_str": "42"}}}

            def run(argv, *, cwd, env):
                self.assertEqual(argv[-2:], [str(tools), "42"])
                self.assertNotIn("BILI_WHALE_CONFIG", env)
                self.assertNotIn("NODE_OPTIONS", env)
                self.assertEqual(env["HOME"], str(cwd))
                self.assertEqual(env["USERPROFILE"], str(cwd))
                self.assertFalse((cwd / ".bili-ai" / "credentials.json").exists())
                return SimpleNamespace(returncode=0, stdout=json.dumps(evidence).encode())

            with patch("fat_fish.external_platform.bili_dynamic_detail._run_read_process", side_effect=run):
                self.assertEqual(asyncio.run(reader.read("42")), evidence)
                with self.assertRaises(ValueError):
                    asyncio.run(reader.read("42&other=1"))

    def test_text_receipt_falls_back_only_for_consistent_public_page(self):
        import asyncio
        from copy import deepcopy
        from unittest.mock import AsyncMock, patch
        from fat_fish.agents.bili_whale import verified_text_dynamic
        from fat_fish.external_platform.bili_dynamic_detail import WhalePublicDynamicReader

        def payload(text, *, account=42, published=100):
            return {"code": 0, "data": {"item": {"id_str": "111", "type": "DYNAMIC_TYPE_WORD",
                    "modules": {"module_author": {"mid": account, "pub_ts": published},
                                "module_dynamic": {"desc": {"text": text}}}}}}

        api = payload(None)
        page = {**payload("approved"), "readback_source": "public_page_plain_text"}
        reader = object.__new__(WhalePublicDynamicReader)
        reader.read = AsyncMock(return_value=api)
        with patch("fat_fish.external_platform.bili_dynamic_detail.read_public_opus_detail", return_value=page) as fallback:
            public = asyncio.run(reader.read_text_detail("111"))
            proof = verified_text_dynamic(public, dynamic_id="111", account="42", body="approved",
                                          anonymous=True, submitted_at=99, checked_at=101)
            self.assertIn("public_page_plain_text", proof.evidence)
            session = {**public, "transport_authentication": "verified_bot"}
            with self.assertRaises(ValueError):
                verified_text_dynamic(session, dynamic_id="111", account="42", body="approved",
                                      anonymous=True, submitted_at=99, checked_at=101)
            proof = verified_text_dynamic({**session, "visibility": "public"}, dynamic_id="111", account="42",
                                          body="approved", anonymous=False, submitted_at=99, checked_at=101)
            self.assertIn("verified_bot", proof.evidence)
            self.assertEqual(fallback.call_count, 1)
            with self.assertRaises(ValueError):
                verified_text_dynamic(public, dynamic_id="111", account="42", body="different",
                                      anonymous=True, submitted_at=99, checked_at=101)
            for inconsistent in (payload(None, account=43), payload(None, published=98)):
                reader.read.return_value = inconsistent
                self.assertEqual(asyncio.run(reader.read_text_detail("111")), inconsistent)
            medium = deepcopy(api)
            medium["data"]["item"]["modules"]["module_dynamic"]["major"] = {"type": "MAJOR_TYPE_DRAW"}
            for terminal in (payload("different"), medium, {"http_status": 410, "dynamic_id": "111"}):
                reader.read.return_value = terminal
                self.assertEqual(asyncio.run(reader.read_text_detail("111")), terminal)
            self.assertEqual(fallback.call_count, 3)
            empty_draw = deepcopy(api)
            item = empty_draw["data"]["item"]
            item["type"] = "DYNAMIC_TYPE_DRAW"
            item["modules"]["module_dynamic"]["major"] = {
                "type": "MAJOR_TYPE_DRAW", "draw": {"id": 10, "items": []}, "archive": None,
            }
            reader.read.return_value = empty_draw
            self.assertIs(asyncio.run(reader.read_text_detail("111")), page)
            item["modules"]["module_dynamic"]["major"]["draw"]["items"].append({"src": "image"})
            self.assertIs(asyncio.run(reader.read_text_detail("111")), empty_draw)
            self.assertEqual(fallback.call_count, 4)

    def test_public_comment_reader_uses_fresh_tool_environment(self):
        import asyncio
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch
        from fat_fish.external_platform.bili_comment_post import CommentIntent, WhaleCommentPublisher

        with tempfile.TemporaryDirectory() as root:
            tools = Path(root) / "tools"
            script = tools / "commands" / "comment.mjs"
            script.parent.mkdir(parents=True)
            script.touch()
            profile = Path(root) / "bot"
            publisher = WhaleCommentPublisher(tools, profile, "42")
            intent = CommentIntent("https://www.bilibili.com/opus/1234", "9051", 11, "test")

            def run(argv, *, cwd, env):
                self.assertEqual(argv[-5:], [intent.target, "9051", "11", "99", ""])
                self.assertNotEqual(Path(cwd), profile)
                self.assertEqual(env["HOME"], str(cwd))
                self.assertNotIn("DEEPSEEK_API_KEY", env)
                return SimpleNamespace(returncode=0, stdout=b"null")

            with patch("fat_fish.external_platform.bili_comment_post._run_read_process", side_effect=run):
                self.assertIsNone(asyncio.run(publisher.read_public(intent, "99")))

    def test_owner_dynamic_login_first_never_upgrades_private_body_to_public_evidence(self):
        import asyncio
        import json
        import tempfile
        from pathlib import Path
        from unittest.mock import AsyncMock, patch
        from fat_fish.integrations.bilibili_read import read_target

        with tempfile.TemporaryDirectory() as root:
            cli = Path(root) / "bili.mjs"
            cli.touch()
            target = "https://www.bilibili.com/opus/1234"
            public = {"code": 0, "data": {"item": {"id_str": "1234", "type": "DYNAMIC_TYPE_WORD"}}}
            verified = {"code": 0, "data": {"item": {
                "id_str": "1234", "type": "DYNAMIC_TYPE_WORD",
                "modules": {"module_dynamic": {"desc": {"text": "account-only body"}}},
            }}}
            env = {"FFA_BILI_WHALE_CLI": str(cli), "FFA_BILI_WHALE_PROFILE_DIR": root, "FFA_BILI_BOT_UID": "42"}
            with patch.dict("os.environ", env), patch(
                    "fat_fish.external_platform.bili_dynamic_detail.WhalePublicDynamicReader") as reader, patch(
                    "fat_fish.integrations.bilibili_read.read_public_opus", return_value=None):
                reader.return_value.read = AsyncMock(return_value=public)
                authenticated = reader.return_value.read_authenticated = AsyncMock(return_value=verified)
                public_result = json.loads(asyncio.run(read_target(target)))
                self.assertEqual(public_result["authentication"], "anonymous")
                self.assertFalse(public_result["body_available"])
                authenticated.assert_not_awaited()
                with patch("fat_fish.external_platform.bili_read_access.read_access", return_value="authenticated"):
                    owner_result = json.loads(asyncio.run(read_target(target, owner_dynamic=True)))
                    self.assertEqual(reader.return_value.read.await_count, 1)
                authenticated.assert_awaited_once_with("1234", profile=root, account="42")
                self.assertEqual(owner_result["authentication"], "verified_bot")
                self.assertEqual(owner_result["status"], "partial")
                self.assertEqual(owner_result["text"], "account-only body")

    def test_daily_dispatch_rechecks_evidence_and_reserved_day_before_sending(self):
        import asyncio
        import tempfile
        from pathlib import Path
        from unittest.mock import AsyncMock
        from fat_fish.communication.model import NotSubmitted
        from fat_fish.external_platform.publication import PublicationStore
        from fat_fish.external_platform.text_publication import TextPublication

        for cross_midnight in (False, True):
            with self.subTest(cross_midnight=cross_midnight), tempfile.TemporaryDirectory() as folder:
                now = [86399]
                has_evidence = [True]
                ledger = PublicationStore(Path(folder) / "operations.db", clock=lambda: now[0])
                revision = ledger.configure_daily("owner", authorize_owner=lambda: True, scopes=("summary",),
                                                  timezone="UTC", expires=100000)

                async def tool(text, check):
                    self.assertEqual(text, "summary")
                    if cross_midnight:
                        now[0] += 2
                    else:
                        has_evidence[0] = False
                    try:
                        check("42")
                    except PermissionError:
                        raise NotSubmitted("revoked") from None
                    self.fail("An invalidated operation reached the platform submission boundary")

                read_back = AsyncMock()
                service = TextPublication(ledger, tool, read_back, "42")
                payload = {"body": "summary", "audience": "public", "media": []}
                result = asyncio.run(service.dispatch_daily(
                    "owner", "op", payload, revision=revision, scope="summary",
                    verify=lambda *_: has_evidence[0], authorize=lambda: True,
                ))
                self.assertEqual(result, "not_submitted")
                read_back.assert_not_awaited()

    def test_proven_preflight_failure_does_not_consume_daily_quota(self):
        import asyncio
        import tempfile
        from pathlib import Path
        from unittest.mock import AsyncMock
        from fat_fish.communication.model import NotSubmitted
        from fat_fish.external_platform.publication import PublicationStore
        from fat_fish.external_platform.text_publication import TextPublication

        with tempfile.TemporaryDirectory() as folder:
            ledger = PublicationStore(Path(folder) / "operations.db", clock=lambda: 100)
            revision = ledger.configure_daily("owner", authorize_owner=lambda: True, scopes=("summary",),
                                              timezone="UTC", expires=200)
            service = TextPublication(ledger, AsyncMock(side_effect=NotSubmitted("profile_of_tool")), AsyncMock(), "42")
            payload = {"body": "summary", "audience": "public", "media": []}

            async def run():
                result = await service.dispatch_daily("owner", "op", payload, revision=revision,
                                                       scope="summary", verify=lambda *_: True, authorize=lambda: True)
                self.assertEqual(result, "not_submitted")
                self.assertIsNotNone(ledger.claim_daily("owner", "different", payload, revision=revision,
                                                        scope="summary", verify=lambda *_: True))
                self.assertIsNone(ledger.claim_daily("owner", "op", payload, revision=revision,
                                                     scope="summary", verify=lambda *_: True))
            asyncio.run(run())
