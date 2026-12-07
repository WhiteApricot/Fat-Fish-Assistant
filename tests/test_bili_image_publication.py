import base64
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock

from fat_fish.communication.model import NotSubmitted
from fat_fish.external_platform.image_publication import ImagePublication, image_description
from fat_fish.external_platform.publication import PublicationStore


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
        self.version, self.digest = self.store.save("owner", "fixture", self.payload, previous_version=0)
        self.owner = True
        self.public_detail = AsyncMock()
        self.stages = []

    def _authorize(self):
        return self.owner

    def _approve(self):
        self.assertTrue(self.store.previewed("owner", "fixture", self.version, self.digest,
                                            artifact=("pdf", "a" * 64)))
        self.assertTrue(self.store.approve("owner", "fixture", self.version, self.digest,
                                          "confirm-event", expires=self.clock + 240))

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

    async def _dispatch(self, service, content=PNG):
        return await service.dispatch_manual("owner", "fixture", self.version, self.digest,
                                             content=content, authorize=self._authorize)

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
        service = ImagePublication(reopened, None, self.public_detail, "42")
        self.assertEqual(await service.reconcile("owner", "fixture", self.version, self.digest,
                                                 authorize=self._authorize), "succeeded")
        self.assertEqual(self.stages, ["upload", "create"])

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
        self.public_detail.assert_not_awaited()

    async def test_preflight_tool_rejection_can_be_classified_without_attempt(self):
        self._approve()
        service = ImagePublication(self.store, AsyncMock(side_effect=NotSubmitted("preflight")),
                                   self.public_detail, "42")
        self.assertEqual(await self._dispatch(service), "not_submitted")
        self.public_detail.assert_not_awaited()
