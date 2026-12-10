import base64
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock

from fat_fish.communication.model import NotSubmitted
from fat_fish.external_platform.image_publication import ImagePublication, image_description
from fat_fish.external_platform.publication import IMAGE_PUBLICATION_EXECUTION_SECONDS, PublicationStore


PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wl2Zt8AAAAASUVORK5CYII=")
CDN = "https://i0.hdslb.com/bfs/new_dyn/verified.png"
NATIVE = "9000000000123456789"


class ImagePublicationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "ledger.db"
        self.clock = 1000
        self.store = PublicationStore(self.path, clock=lambda: self.clock)
        self.payload = {"body": "fixture body", "audience": "public", "kind": "bilibili_dynamic_image",
                        "account": "42", "media": [image_description(PNG)]}
        self.version, self.digest = self.store.save("owner", "fixture", self.payload, previous_version=0, image=PNG)
        self.owner = True
        self.public_detail = AsyncMock()
        self.stages = []

    def _authorize(self):
        return self.owner

    def _approve(self, *, seconds=240):
        self.assertTrue(self.store.previewed("owner", "fixture", self.version, self.digest,
                                            artifact=("pdf", "a" * 64)))
        self.assertTrue(self.store.approve("owner", "fixture", self.version, self.digest,
                                          "confirm-event", expires=self.clock + seconds))

    def _detail(self, src):
        return {"code": 0, "data": {"item": {"id_str": NATIVE, "type": "DYNAMIC_TYPE_DRAW", "modules": {
            "module_author": {"mid": 42, "pub_ts": 1000},
            "module_dynamic": {"desc": {"text": self.payload["body"]}, "major": {
                "type": "MAJOR_TYPE_DRAW", "draw": {"items": [{"src": src, "width": 1, "height": 1}]}},
            },
        }}}}

    async def _tool(self, body, content, *, width, height, authorize):
        self.assertEqual((body, content, width, height), ("fixture body", PNG, 1, 1))
        for stage in ("upload", "create"):
            authorize("42", stage)
            self.stages.append(stage)
        return {"id": NATIVE, "image": CDN}

    async def _dispatch(self, service, content=PNG, **options):
        return await service.dispatch_manual("owner", "fixture", self.version, self.digest,
                                             content=content, authorize=self._authorize, **options)

    async def test_exact_approved_bytes_and_restart_readback(self):
        service = ImagePublication(self.store, self._tool, self.public_detail, "42")
        self.assertEqual(await self._dispatch(service), "not_claimed")
        self._approve()
        self.assertEqual(await self._dispatch(service, PNG + b"changed"), "not_claimed")
        self.public_detail.return_value = self._detail(CDN.replace("verified", "other"))
        self.assertEqual(await self._dispatch(service), "unknown")
        self.assertEqual(await self._dispatch(service), "not_claimed")
        self.assertEqual(self.stages, ["upload", "create"])
        self.assertEqual(self.store.pending_image_submission("owner", "fixture", self.version, self.digest), CDN)
        self.public_detail.return_value = self._detail(CDN)
        reopened = PublicationStore(self.path, clock=lambda: self.clock)
        self.assertEqual(reopened.image_dispatch_stages("owner", "fixture", self.version, self.digest),
                         ("upload", "create"))
        self.assertEqual(reopened.image_dispatch_stages("other", "fixture", self.version, self.digest), ())
        service = ImagePublication(reopened, None, self.public_detail, "42")
        self.assertEqual(await service.reconcile("owner", "fixture", self.version, self.digest,
                                                 authorize=self._authorize), "succeeded")
        self.assertEqual(self.stages, ["upload", "create"])

    async def test_ordered_multi_image_publication_reconciles_only_exact_sequence(self):
        from io import BytesIO
        from PIL import Image
        from fat_fish.external_platform.image_publication import image_group_description, pack_images

        output = BytesIO()
        Image.new("RGB", (2, 1), "blue").save(output, "PNG")
        images = (PNG, output.getvalue())
        content = pack_images(images)
        self.payload["media"] = image_group_description(content)
        self.version, self.digest = self.store.save("owner", "fixture", self.payload,
                                                    previous_version=self.version, image=content)
        self._approve(seconds=90)
        other = CDN.replace("verified", "second")

        async def show_progress():
            self.assertEqual(self.store.operation_state("owner", "fixture", self.version, self.digest), "unknown")
            self.assertEqual(self.store.image_dispatch_stages("owner", "fixture", self.version, self.digest), ())

        progress = AsyncMock(side_effect=show_progress)

        async def submit(body, pictures, *, authorize):
            progress.assert_awaited_once()
            self.assertEqual(pictures, images)
            for _ in pictures:
                authorize("42", "upload")
                self.stages.append("upload")
            # The fixed tool waits for its native write interval before create.
            self.clock += 120
            authorize("42", "create")
            self.stages.append("create")
            return {"id": NATIVE, "images": [CDN, other]}

        multi = AsyncMock(side_effect=submit)
        single = AsyncMock()
        service = ImagePublication(self.store, single, self.public_detail, "42", submit_images_checked=multi)
        self.assertEqual(await self._dispatch(service, pack_images(images[::-1]), on_claim=progress), "not_claimed")
        progress.assert_not_awaited()
        result = self._detail(CDN)
        modules = result["data"]["item"]["modules"]
        modules["module_author"]["pub_ts"] = self.clock + 120
        pictures = modules["module_dynamic"]["major"]["draw"]["items"]
        pictures.insert(0, {"src": other, "width": 2, "height": 1})
        self.public_detail.return_value = result
        self.assertEqual(await self._dispatch(service, content, on_claim=progress), "unknown")
        self.assertEqual(await self._dispatch(service, content), "not_claimed")
        pictures.reverse()
        pictures[0]["src"] = CDN.replace("https://", "http://", 1)
        pictures[0]["url"] = CDN
        pictures[1]["src"] = other.replace("https://", "http://", 1)
        reopened = PublicationStore(self.path, clock=lambda: self.clock)
        service = ImagePublication(reopened, None, self.public_detail, "42")
        self.assertEqual(await service.reconcile("owner", "fixture", self.version, self.digest,
                                                 authorize=self._authorize), "succeeded")
        self.assertEqual(self.stages, ["upload", "upload", "create"])
        single.assert_not_awaited()
        multi.assert_awaited_once()

    async def test_anonymous_photo_detail_rejects_conflicting_or_unapproved_urls(self):
        from fat_fish.external_platform.image_publication import public_image_snapshot, public_image_url

        plain = CDN.replace("https://", "http://", 1)
        self.assertFalse(public_image_url(plain))
        for invalid in (CDN.replace("verified", "different"), plain + "?query=go",
                        plain.replace("hdslb.com", "hdslb.com.example.test"), plain + "\n"):
            with self.subTest(invalid=invalid):
                data = self._detail(plain)
                picture = data["data"]["item"]["modules"]["module_dynamic"]["major"]["draw"]["items"][0]
                picture["url"] = invalid
                self.assertIsNone(public_image_snapshot(data, dynamic_id=NATIVE, account="42"))

    async def test_image_receipt_defers_readback_and_still_requires_public_caption(self):
        self._approve()
        service = ImagePublication(self.store, self._tool, self.public_detail, "42")
        args = "owner", "fixture", self.version, self.digest
        self.assertEqual(await self._dispatch(service, defer_reconcile=True), "accepted")
        self.public_detail.assert_not_awaited()
        self.assertEqual(self.store.pending_submission(*args)[1], NATIVE)
        self.assertIsNone(self.store.verified_submission(*args))
        detail = self._detail(CDN)
        modules = detail["data"]["item"]["modules"]
        modules["module_dynamic"]["desc"]["text"] = None
        self.public_detail.return_value = detail
        self.assertEqual(await service.reconcile(*args, authorize=self._authorize), "unknown")
        self.public_detail.return_value = self._detail(CDN)
        self.assertEqual(await service.reconcile(*args, authorize=self._authorize), "succeeded")
        self.assertEqual(self.stages, ["upload", "create"])

    def test_image_bridge_projects_documented_upload_identifier_without_requesting_it(self):
        import json
        import os
        import shutil
        import subprocess

        node = shutil.which("node")
        if not node:
            self.skipTest("Node is required for the image publication bridge fixture")
        bridge = Path(__file__).resolve().parents[1] / "src/fat_fish/external_platform/bili_dynamic_post.mjs"
        root = self.path.parent
        (root / "commands").mkdir()
        (root / "lib").mkdir()
        (root / "approved.png").write_bytes(PNG)
        second = PNG + b"other asset"
        (root / "approved-2.png").write_bytes(second)
        (root / "lib/bili-api.mjs").write_text(
            "export const signWbi = ({csrf}) => 'csrf=' + csrf + '&wts=10&w_rid=' + 'a'.repeat(32)",
            encoding="utf-8")
        (root / "lib/json-exact.mjs").write_text("export const exactJson = response => response.json()", encoding="utf-8")
        (root / "commands/dynamic-image.mjs").write_text("""
import fs from 'node:fs'
const csrf = 'a'.repeat(32), headers = {cookie: 'bili_jct=' + csrf}
const form = new FormData()
form.append('file_up', new Blob([fs.readFileSync(process.argv[3])], {type:'image/png'}), 'approved.png')
form.append('category', 'daily')
form.append('csrf', csrf)
await fetch('https://api.bilibili.com/x/web-interface/nav', {headers})
const upload = await fetch('https://api.bilibili.com/x/dynamic/feed/draw/upload_bfs',
    {method:'POST',headers,body:form})
const {data} = await upload.json()
const pics = [{img_src:data.image_url,img_width:data.image_width,img_height:data.image_height,img_size:data.img_size}]
const dyn_req = {scene:2,pics,meta:{},content:{contents:[{type:1,raw_text:'fixture',biz_id:''}]}}
await fetch('https://api.bilibili.com/x/dynamic/feed/create/dyn?wts=10&w_rid='+'a'.repeat(32),
    {method:'POST',headers,body:JSON.stringify({csrf,dyn_req})})
""", encoding="utf-8")
        transport = root / "network.mjs"
        primary = "https://i0.hdslb.com/bfs/new_dyn/8ad5640045a114b62580614cb512bbc32095498218.png"
        alternate = CDN.replace("verified", "second")
        cases = (("accepted", "", 0), ("lookalike", "upload_invalid_cdn", 1),
                 ("size-zero", "upload_size_zero", 2), ("dimensions", "upload_dimensions_mismatch", 1))
        for mode, reason, failure_asset in cases:
            with self.subTest(mode=mode):
                transport.write_text(f"""
import assert from 'node:assert/strict'
let count = 0
globalThis.fetch = async (address, options) => {{
  const url = new URL(address), mode = {json.dumps(mode)}
  assert.equal(url.origin,'https://api.bilibili.com')
  assert.equal(options.redirect,'error')
  if (url.pathname.endsWith('/nav')) return Response.json({{code:0,data:{{isLogin:true,mid:42}}}})
  if (url.pathname.endsWith('/upload_bfs')) {{
    count += 1
    assert.equal((await options.body.get('file_up').arrayBuffer()).byteLength,count===1?{len(PNG)}:{len(second)})
    let image_url = count===1 ? {json.dumps(primary.replace("https://", "http://", 1))} : {json.dumps(alternate)}
    if (mode==='lookalike') image_url=image_url.replace('hdslb.com','hdslb.com.example.test')
    return Response.json({{code:0,data:{{image_url,image_width:mode==='dimensions'?2:1,image_height:1,
      img_size:mode==='size-zero'&&count===2?0:6.261}}}})
  }}
  assert.equal(mode,'accepted')
  assert.ok(url.pathname.endsWith('/create/dyn'))
  assert.deepEqual(JSON.parse(options.body).dyn_req.pics.map(pic=>pic.img_src),{json.dumps([primary, alternate])})
  return Response.json({{code:0,data:{{dyn_id_str:{json.dumps(NATIVE)}}}}})
}}
""", encoding="utf-8")
                request = {"jsonrpc": "2.0", "id": 1, "method": "publication/submit-image",
                           "params": {"body": "fixture", "assets": [image_description(PNG), image_description(second)]}}
                stages = ["upload", "upload", "create"] if not failure_asset else ["upload"] * failure_asset
                frames = [request, *({"jsonrpc": "2.0", "id": f"authorize-{stage}", "result": True} for stage in stages)]
                result = subprocess.run([node, "--import", transport.as_uri(), str(bridge), str(root), "42", str(root)],
                    input="\n".join(map(json.dumps, frames)) + "\n", text=True, capture_output=True, timeout=12,
                    env={key: value for key, value in os.environ.items() if key.upper() in {"PATH", "WINDIR", "SYSTEMROOT"}})
                self.assertEqual(result.returncode, 0, result.stderr)
                outputs = [json.loads(line) for line in result.stdout.splitlines()]
                self.assertEqual([item["params"]["stage"] for item in outputs[:-1]], stages)
                if failure_asset:
                    self.assertEqual(outputs[-1]["result"], {"status": "unknown", "platform": {
                        "http": 200, "code": 0, "stage": "upload", "asset": failure_asset, "reason": reason,
                    }})
                else:
                    self.assertEqual(outputs[-1]["result"], {"id": NATIVE, "images": [primary, alternate]})

    async def test_revocation_after_upload_preserves_unknown_without_create(self):
        async def revoke_after_upload(body, content, *, width, height, authorize):
            authorize("42", "upload")
            self.stages.append("upload")
            self.owner = False
            try:
                authorize("42", "create")
            except PermissionError:
                raise OSError("interrupted") from None
            self.fail("Create unexpectedly authorized")

        self._approve()
        service = ImagePublication(self.store, revoke_after_upload, self.public_detail, "42")
        self.assertEqual(await self._dispatch(service), "unknown")
        self.owner = True
        self.assertEqual(await self._dispatch(service), "not_claimed")
        self.assertEqual(self.stages, ["upload"])
        reopened = PublicationStore(self.path, clock=lambda: self.clock)
        self.assertEqual(reopened.image_dispatch_stages("owner", "fixture", self.version, self.digest), ("upload",))
        self.assertIsNone(reopened.release_image_stage("owner", "fixture", self.version, self.digest, "create",
                                                      execution="another-dispatch"))
        self.public_detail.assert_not_awaited()

    async def test_cannot_start_an_image_execution_with_an_expired_approval(self):
        self._approve(seconds=90)
        self.clock += 90
        submit = AsyncMock()
        service = ImagePublication(self.store, submit, self.public_detail, "42")
        self.assertEqual(await self._dispatch(service), "not_claimed")
        self.assertEqual(self.store.image_dispatch_stages("owner", "fixture", self.version, self.digest), ())
        submit.assert_not_awaited()

    async def test_expired_execution_denies_create_even_when_tool_resumes(self):
        async def stalled_tool(body, content, *, width, height, authorize):
            authorize("42", "upload")
            self.clock += IMAGE_PUBLICATION_EXECUTION_SECONDS
            authorize("42", "create")
            self.fail("Create unexpectedly authorized")

        self._approve(seconds=90)
        service = ImagePublication(self.store, stalled_tool, self.public_detail, "42")
        self.assertEqual(await self._dispatch(service), "unknown")
        self.assertEqual(self.store.image_dispatch_stages("owner", "fixture", self.version, self.digest), ("upload",))
        self.assertEqual(await self._dispatch(service), "not_claimed")
        self.public_detail.assert_not_awaited()

    def test_followup_upload_requires_the_original_live_execution(self):
        self._approve(seconds=90)
        operation = ("owner", "fixture", self.version, self.digest)
        self.assertIsNotNone(self.store.claim(*operation, authorize=self._authorize, image_execution="claimed-dispatch"))
        self.assertEqual(self.store.release_image_stage(*operation, "upload", execution="claimed-dispatch"), self.clock)
        self.assertIsNone(self.store.release_image_stage(*operation, "upload", execution="another-dispatch",
                                                        repeat_upload=True))
        self.clock += IMAGE_PUBLICATION_EXECUTION_SECONDS
        self.assertIsNone(self.store.release_image_stage(*operation, "upload", execution="claimed-dispatch",
                                                        repeat_upload=True))

    async def test_expired_asset_is_inaccessible_and_prevents_dispatch(self):
        self.clock += 86300
        self._approve()
        self.clock += 120
        self.assertIsNone(self.store.image_asset("owner", "fixture", self.version, self.digest))
        service = ImagePublication(self.store, self._tool, self.public_detail, "42")
        self.assertEqual(await self._dispatch(service), "not_claimed")
        self.store.expire_image_assets()
        self.assertIsNone(self.store.image_asset("owner", "fixture", self.version, self.digest))
        self.assertEqual(self.stages, [])

    async def test_only_create_stage_can_settle_an_explicit_csrf_rejection(self):
        from fat_fish.external_platform.bili_dynamic_post import DynamicCsrfRejected

        async def rejected(body, content, *, width, height, authorize):
            authorize("42", "upload")
            authorize("42", "create")
            raise DynamicCsrfRejected

        self._approve()
        submit = AsyncMock(side_effect=rejected)
        service = ImagePublication(self.store, submit, self.public_detail, "42")
        self.assertEqual(await self._dispatch(service), "failed")
        self.assertEqual(await self._dispatch(service), "not_claimed")
        submit.assert_awaited_once()
        self.public_detail.assert_not_awaited()

    async def test_preflight_tool_rejection_can_be_classified_without_attempt(self):
        self._approve()
        service = ImagePublication(self.store, AsyncMock(side_effect=NotSubmitted("preflight")),
                                   self.public_detail, "42")
        self.assertEqual(await self._dispatch(service), "not_submitted")
        self.public_detail.assert_not_awaited()


    async def test_only_upload_stage_cannot_be_mistaken_for_create_rejection(self):
        from unittest.mock import patch
        from fat_fish.external_platform.bili_dynamic_post import WhaleTextPublisher

        home = self.path.parent
        (home / "commands").mkdir()
        (home / "commands/dynamic.mjs").touch()
        (home / "commands/dynamic-image.mjs").touch()
        (home / ".bili-ai").mkdir()
        (home / ".bili-ai/credentials.json").touch()
        publisher = WhaleTextPublisher(home, home, "42")
        authorized = []

        def transport(*args, reverse, **kwargs):
            class Scope:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *error):
                    pass

                async def call(self, method, params):
                    if method != "publication/submit-image":
                        raise AssertionError(method)
                    await reverse({"id": "authorize-upload", "method": "publication/authorize",
                                   "params": {"uid": "42", "stage": "upload"}})
                    return {"status": "unknown", "platform": {"stage": "upload", "http": 200, "code": -111}}

            return Scope()

        with patch("fat_fish.external_platform.bili_dynamic_post.DshStdio", transport), patch(
            "fat_fish.external_platform.bili_dynamic_post.whale_tool_environment", return_value={}
        ), self.assertLogs("fat_fish.external_platform.bili_dynamic_post", level="INFO") as logs:
            result = await publisher.submit_image("fixture", PNG, width=1, height=1,
                                                   authorize=lambda *args: authorized.append(args))
        self.assertIsNone(result)
        self.assertEqual(authorized, [("42", "upload")])
        self.assertIn("upload, HTTP 200, platform code -111", logs.output[0])

    async def test_fixed_bridge_classifies_only_authorized_platform_receipts(self):
        from unittest.mock import patch
        from fat_fish.external_platform.bili_dynamic_post import DynamicCsrfRejected, WhaleTextPublisher
        from fat_fish.external_platform.bili_write_alarms import BiliWriteAlarms

        home = self.path.parent
        (home / "commands").mkdir()
        (home / "commands/dynamic.mjs").touch()
        (home / ".bili-ai").mkdir()
        (home / ".bili-ai/credentials.json").touch()
        alarms = BiliWriteAlarms(self.path)
        client = WhaleTextPublisher(home, home, "42", alarm_scope=(self.path, "owner"))
        cases = ((200, -111, True, ()), (200, -111, False, ()), (200, -352, False, ()),
                 (200, 0, True, ()), (200, -352, True, ("风控",)), (429, None, True, ("风控", "限流")))
        for http, code, approved, expected in cases:
            with self.subTest(http=http, code=code, approved=approved):
                def transport(*args, reverse, **kwargs):
                    class Scope:
                        async def __aenter__(self):
                            return self

                        async def __aexit__(self, *error):
                            pass

                        async def call(self, method, params):
                            if approved:
                                await reverse({"id": "authorize", "method": "publication/authorize",
                                               "params": {"uid": "42"}})
                            return {"status": "unknown", "platform": {"http": http, "code": code}}

                    return Scope()

                with patch("fat_fish.external_platform.bili_dynamic_post.DshStdio", transport), patch(
                    "fat_fish.external_platform.bili_dynamic_post.whale_tool_environment", return_value={},
                ):
                    if approved and code == -111:
                        with self.assertRaises(DynamicCsrfRejected):
                            await client.submit("fixture body", lambda _: None)
                    else:
                        self.assertIsNone(await client.submit("fixture body", lambda _: None))
                status = alarms.current("owner", "42", authorize=lambda: True)
                self.assertEqual(len(status), len(expected))
                for term, notice in zip(expected, status):
                    self.assertIn(term, notice)
        self.assertEqual(alarms.current("owner", "43", authorize=lambda: True), ())
        self.assertEqual(alarms.current("owner", "42", authorize=lambda: False), ())


class ImagePublicationCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_restart_recovers_only_exact_owner_room_and_reads_once(self):
        from hashlib import sha256
        from types import SimpleNamespace
        from unittest.mock import patch

        from fat_fish.communication.model import Account, ChatKind, Conversation, MessageEvent, ProviderId, key
        from fat_fish.core.identity import Role
        from fat_fish.gateway.platform_gateway import PlatformGateway

        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        first = PlatformGateway(private=folder)
        clock = [100.0]
        path = first.path.with_name("ffa-external-operations.db")
        ledger = PublicationStore(path, clock=lambda: clock[0])
        provider = ProviderId("qq", "fixture")
        sender = Account(provider, "actor")
        room = Conversation(provider, "bot", ChatKind.PRIVATE, "actor", "original")
        other = Conversation(provider, "bot", ChatKind.PRIVATE, "actor", "another")
        operation = "fixture-op"
        owner = SimpleNamespace(role=Role.OWNER, principal_id="owner")
        journal = {"body": "公开测试文字", "audience": "public", "media": [], "account": "42"}
        scope = sha256(key("bili-dynamic", "owner", sender.storage_key, room.storage_key).encode()).hexdigest()
        version, digest = ledger.save("owner", operation, journal, previous_version=0)
        self.assertTrue(ledger.previewed("owner", operation, version, digest))
        self.assertTrue(ledger.approve("owner", operation, version, digest, "approve", expires=180))
        self.assertIsNotNone(ledger.claim("owner", operation, version, digest, authorize=lambda: True,
                                         receipt_scope=scope, receipt_origin=(room.storage_key, sender.subject)))
        self.assertTrue(ledger.release_manual_submission("owner", operation, version, digest, account="42"))
        self.assertFalse(ledger.record_not_submitted("owner", operation, version, digest, "preflight"))
        self.assertTrue(ledger.remember_submission("owner", operation, version, digest, native_id="567",
                                                  account="42", submitted_at=100))
        clock[0] = 132

        gateway = PlatformGateway(private=folder)
        runtime = SimpleNamespace(authorize=lambda _: owner, send=AsyncMock())

        async def verify(owner_id, ident, rev, fingerprint, *, authorize):
            self.assertTrue(authorize())
            self.assertTrue(ledger.settle(owner_id, ident, rev, fingerprint, succeeded=True, evidence="readback"))
            return "succeeded"

        service = SimpleNamespace(reconcile=AsyncMock(side_effect=verify))
        with patch.dict("os.environ", {"FFA_BILI_BOT_UID": "42"}), \
                patch.object(gateway, "communication", return_value=runtime), \
                patch.object(gateway, "_bili_text_publication", return_value=service):
            denied = await gateway._bili_publication_command(
                runtime, MessageEvent(other, sender, "query", 1, ""), owner, ("reconcile",), None,
            )
            self.assertIn("没有可核验", denied)
            await gateway._recover_bili_publication_readback(ledger)
            await gateway._bili_publication_readbacks[operation]
        service.reconcile.assert_awaited_once()
        runtime.send.assert_awaited_once()
        self.assertEqual(runtime.send.await_args.args[:2], (sender, room))
        self.assertEqual(ledger.recoverable_manual_readbacks("42"), [])

    async def test_later_public_proof_is_automatically_sent_to_original_room_once(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        from fat_fish.gateway.platform_gateway import PlatformGateway

        folder = self.enterContext(tempfile.TemporaryDirectory())
        gateway = PlatformGateway(private=Path(folder))
        runtime = SimpleNamespace(send=AsyncMock())
        message = SimpleNamespace(sender="owner", conversation="original-room")
        verify = AsyncMock(side_effect=["unknown", "succeeded"])
        with patch("fat_fish.gateway.platform_gateway.asyncio.sleep", new=AsyncMock()):
            for _ in range(2):
                gateway._queue_bili_publication_readback(runtime, message, "fixture", authorized=lambda: True,
                                                        verify=verify, receipt="已独立核验。")
            await gateway._bili_publication_readbacks["fixture"]
        self.assertEqual(verify.await_count, 2)
        runtime.send.assert_awaited_once()
        actor, room, outgoing, dispatch = runtime.send.await_args.args
        self.assertEqual((actor, room, outgoing.text, dispatch),
                         ("owner", "original-room", "【系统】已独立核验。", "bili-publication-verified:fixture"))
        self.assertTrue(runtime.send.await_args.kwargs["recheck"]())

    async def test_complete_preview_replacement_and_exact_dispatch(self):
        import os
        from types import SimpleNamespace
        from unittest.mock import patch
        from fat_fish.communication.model import Account, Capability, ChatKind, Conversation, Media, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.gateway.platform_gateway import PlatformGateway

        folder = self.enterContext(tempfile.TemporaryDirectory())
        gateway = PlatformGateway(private=Path(folder))
        gateway._send_command_receipt = AsyncMock(return_value="submitted")
        owner = SimpleNamespace(role=Role.OWNER, principal_id="owner")
        provider = ProviderId("qq", "fixture")
        room = Conversation(provider, "bot", ChatKind.PRIVATE, "actor", "actor")
        sender = Account(provider, "actor")
        slot = SimpleNamespace(provider=SimpleNamespace(capabilities={Capability.IMAGE, Capability.MEDIA}))
        runtime = SimpleNamespace(authorize=lambda _: owner, connections={provider: slot})
        delivered = []
        attachment = Media("image", "fixture")
        from fat_fish.external_platform.image_publication import pack_images

        replacement = PNG + b"distinct test bytes"
        bundle = pack_images((replacement, PNG))
        source = AsyncMock(side_effect=[PNG, bundle])

        async def deliver(actor, target, outgoing, token, *, recheck):
            self.assertEqual((actor, target), (sender, room))
            self.assertTrue(recheck())
            paths = [Path(media.reference) for media in outgoing.media]
            self.assertTrue(all(path.exists() for path in paths))
            delivered.append((paths, [path.read_bytes() for path in paths], outgoing.text))
            return len(delivered) > 1

        runtime.send = AsyncMock(side_effect=deliver)

        async def command(text, event_id, media=()):
            msg = SimpleNamespace(text=text, event_id=event_id, media=media, conversation=room, sender=sender)
            event = SimpleNamespace(get_extra=lambda *args: None)
            method = gateway._role_command if text == "/confirm" else gateway._bili_command
            return await method(runtime, msg, owner, text.split(), event)

        with patch.dict(os.environ, {"FFA_BILI_BOT_UID": "42"}), patch(
                "fat_fish.gateway.publication_image.publication_image", new=source):
            result = await command("/bili publish draft 完整正文", "draft", (attachment,))
            self.assertIn("未确认完整预览送达", result)
            self.assertEqual(delivered[0][1], [PNG])
            self.assertIn("/confirm", delivered[0][2])
            self.assertIn("尚未完成", await command("/confirm", "early-confirm"))
            self.assertIsNone(await command("/bili publish preview draft text", "full-preview"))
            self.assertIsNone(await command("/bili publish edit draft 1 新版", "replace", (attachment, attachment)))
            self.assertEqual(delivered[2][1], [replacement, PNG])
            self.assertFalse(any(path.exists() for paths, _, _ in delivered for path in paths))
            self.assertNotIn("SHA-256", delivered[2][2])
            store = PublicationStore(gateway.path.with_name("ffa-external-operations.db"))

            async def submit(owner, operation, version, digest, **options):
                gateway._send_command_receipt.assert_not_awaited()
                self.assertEqual(store.operation_state(owner, operation, version, digest), "approved")
                claimed = store.claim(owner, operation, version, digest, authorize=options["authorize"])
                self.assertIsNotNone(claimed)
                await options["on_claim"]()
                gateway._send_command_receipt.assert_awaited_once()
                self.assertEqual(store.operation_state(owner, operation, version, digest), "unknown")
                return "unknown"

            dispatch = AsyncMock(side_effect=submit)
            gateway._bili_image_publication = lambda ledger, for_send, owner: SimpleNamespace(dispatch_manual=dispatch)
            self.assertIn("不会重发", await command("/confirm", "effect"))
            self.assertEqual(dispatch.await_args.kwargs["content"], bundle)
            self.assertEqual(dispatch.await_args.args[2], 2)
            await command("/confirm", "duplicate")
            dispatch.assert_awaited_once()
        gateway._send_command_receipt.assert_awaited_once()
        self.assertIn("已确认这版图文", gateway._send_command_receipt.await_args.args[2])

    async def test_lark_recent_image_is_private_and_remains_recall_checked(self):
        from fat_fish.gateway.publication_image import RecentPublicationImages

        cache = RecentPublicationImages()
        scope = ("owner", "lark-thread")
        other = ("owner", "qq-thread")
        lark_image = ("base64://aW1hZ2UtZml4dHVyZQ==",)
        visible = [True]
        cache.remember(scope, "inbound-lark", lark_image, platform="lark", source_allowed=lambda: visible[0])
        cache.remember(other, "inbound-qq", lark_image, platform="qq")
        self.assertEqual(cache.count(scope), 1)
        self.assertEqual(cache.resolve(scope, 1), lark_image)
        self.assertEqual(cache.resolve(other, 1), ())
        self.assertTrue(cache.source_guards(scope, lark_image)[0]())
        visible[0] = False
        self.assertEqual(cache.count(scope), 0)
        self.assertFalse(cache.source_guards(scope, lark_image)[0]())

    async def test_natural_draft_can_reference_two_separate_recent_image_messages(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.gateway.platform_gateway import PlatformGateway
        from fat_fish.gateway.publication_image import RecentPublicationImages
        from fat_fish.gateway.publication_request import publication_candidate

        folder = self.enterContext(tempfile.TemporaryDirectory())
        gateway = PlatformGateway(private=Path(folder))
        now = [1000]
        cache = RecentPublicationImages(clock=lambda: now[0])
        gateway._recent_publication_images = cache
        gateway._bili_publication_command = AsyncMock(return_value="preview")
        provider = ProviderId("qq", "fixture")
        room = Conversation(provider, "bot", ChatKind.PRIVATE, "actor", "actor")
        sender = Account(provider, "actor")
        command = "拿这两张图去发个B站动态 配个文说今天又学到新知识了 然后再说一句晚安"
        self.assertTrue(publication_candidate("用刚刚我们聊过的两张漫画发个 B 站动态"))
        message = SimpleNamespace(conversation=room, sender=sender, event_id="command", media=())
        owner = SimpleNamespace(role=Role.OWNER, principal_id="owner")
        event = SimpleNamespace(get_extra=lambda *_: None, unified_msg_origin="test")
        actor = ("owner", sender.storage_key)
        scope = actor, room.storage_key
        refs = ("https://gchat.qpic.cn/first", "https://gchat.qpic.cn/second")
        cache.remember(scope, "first-message", (refs[0],))
        cache.remember(scope, "second-message", (refs[1],))
        cache.remember((actor, "other-room"), "private", ("https://gchat.qpic.cn/other",))
        cache.remember(scope, "second-message", (refs[1],))
        self.assertTrue(publication_candidate("发一条 B 站动态，写一句今晚收工的感想。"))
        self.assertFalse(publication_candidate("帮我在 B 站搜一下视频"))
        draft = AsyncMock(return_value="看漫画时记下的一点想法。")
        with patch("fat_fish.gateway.platform_gateway.generate_publication", draft):
            response = await gateway._natural_bili_publication(
                None, message, owner, event, ("draft", command), lambda: True, image_source="recent")
            self.assertEqual(response, "preview")
            self.assertEqual(draft.await_args.kwargs["attachments"], 2)
            self.assertEqual(gateway._bili_publication_command.await_args.kwargs["recent_images"], refs)
            now[0] += 901
            response = await gateway._natural_bili_publication(
                None, message, owner, event, ("draft", command), lambda: True, image_source="recent")
            self.assertIn("重新发送", response)
            self.assertEqual(draft.await_count, 1)

    async def test_natural_draft_accepts_images_without_assuming_visual_analysis(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from fat_fish.communication.model import Account, ChatKind, Conversation, Media, ProviderId
        from fat_fish.core.identity import Role
        from fat_fish.gateway.platform_gateway import PlatformGateway

        folder = self.enterContext(tempfile.TemporaryDirectory())
        gateway = PlatformGateway(private=Path(folder))
        gateway._bili_publication_command = AsyncMock(return_value="preview")
        provider = ProviderId("qq", "fixture")
        room = Conversation(provider, "bot", ChatKind.PRIVATE, "actor", "actor")
        sender = Account(provider, "actor")
        message = SimpleNamespace(conversation=room, sender=sender, event_id="test",
                                  media=(Media("image", "first"), Media("image", "second")))
        owner = SimpleNamespace(role=Role.OWNER, principal_id="owner")
        event = SimpleNamespace(get_extra=lambda *_: None, unified_msg_origin="test")
        draft = AsyncMock(return_value="晚安，今天就到这里。")
        with patch("fat_fish.gateway.platform_gateway.generate_publication", draft):
            response = await gateway._natural_bili_publication(
                None, message, owner, event, ("draft", "配上这两张图，写一句晚安"), lambda: True)
            self.assertEqual(response, "preview")
            self.assertEqual(draft.await_args.kwargs["attachments"], 2)
            self.assertEqual(gateway._bili_publication_command.await_args.args[1].media, message.media)
            response = await gateway._natural_bili_publication(
                None, message, owner, event, ("draft", "说说看到之后的感想"), lambda: True)
            self.assertEqual(response, "preview")
            self.assertTrue(draft.await_args.kwargs["missing_visual_evidence"])
            self.assertIsNone(draft.await_args.kwargs["picture_observation"])
            self.assertTrue(gateway._bili_publication_command.await_args.kwargs["visual_notice"])

    async def test_onebot_preview_requires_native_message_id_and_uses_current_route(self):
        from types import SimpleNamespace
        from fat_fish.adapters.onebot_communication import OneBotCommunication
        from fat_fish.communication.model import ChatKind, Conversation, Media, NotSubmitted, Outgoing, ProviderId

        folder = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(folder) / "fixture.png"
        path.write_bytes(PNG)
        platform = object.__new__(OneBotCommunication)
        platform.bot = "42"
        room = Conversation(ProviderId("qq", "fixture"), "42", ChatKind.PRIVATE, "73", "73")
        platform.routes = {room: "origin"}
        platform.healthy = AsyncMock(return_value=True)
        api = AsyncMock(side_effect=[{}, {"message_id": "123"}])
        platform.context = SimpleNamespace(platform_instance=lambda: SimpleNamespace(
            get_client=lambda: SimpleNamespace(call_action=api)))
        outgoing = Outgoing("完整预览", (Media("image", str(path), "image/png"),))
        with self.assertRaises(NotSubmitted):
            await platform.send_checked(room, outgoing, lambda: False)
        api.assert_not_awaited()
        with self.assertRaises(ConnectionError):
            await platform.send_checked(room, outgoing, lambda: True)
        await platform.send_checked(room, outgoing, lambda: True)
        self.assertEqual(api.await_args.args, ("send_private_msg",))
        self.assertEqual(api.await_args.kwargs["user_id"], 73)
        self.assertEqual([segment["type"] for segment in api.await_args.kwargs["message"]], ["text", "image"])
