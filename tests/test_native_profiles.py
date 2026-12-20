from test_memory_page_contract import PageFixture


class ProfileTests(PageFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.page.dashboard_scope = lambda: (self.scope, "verified")
        result = await self.call("memories/create", text="我喜欢海星")
        await self.wait_for_commit(result["operation"])

    async def native(self, path="profiles", **data):
        return await self.page.dispatch_native(path, "admin", data)

    async def detail(self):
        item, = (await self.native())["profiles"]
        return (await self.native("profiles/detail", id=item["id"]))["profile"]

    async def test_edit_delete_and_recall(self):
        record = await self.detail()
        old_tab = await self.detail()
        fields = record["profile"]
        fields["basic"]["事实"] = "我喜欢海豚"
        fields["preferences"]["颜色"] = "蓝色"
        saved = (await self.native("profiles/update", id=record["id"], profile=fields))["profile"]
        self.assertGreater(saved["version"], record["version"])
        self.assertEqual(saved["profile"], fields)
        with self.assertRaises(LookupError):
            await self.native("profiles/delete", id=old_tab["id"])
        history = await self.native("profiles/history", id=record["id"])
        self.assertNotIn("海星", str(history))
        self.assertIn("蓝色", str((await self.call("recall/test", query="海豚"))["items"]))
        self.assertTrue((await self.native("profiles/delete", id=record["id"]))["deleted"])
        self.assertFalse((await self.native())["profiles"])
        self.assertFalse((await self.call("recall/test", query="海豚"))["items"])

    async def test_external_change_and_unauthorized(self):
        self.assertFalse((await self.native(scope="other"))["profiles"])
        record = await self.detail()
        with self.assertRaises(LookupError):
            await self.page.dispatch_native("profiles/delete", "other", {"id":record["id"]})
        row, = (await self.call("memories"))["items"]
        changed = await self.call("memories/update", **dict(row, text="我喜欢海豹"))
        await self.wait_for_commit(changed["operation"])
        for path in ("profiles/delete", "profiles/update"):
            with self.assertRaises(LookupError):
                await self.native(path, id=record["id"], profile=record["profile"])
        self.assertIn("海豹", str(await self.native()))
        self.allowed = False
        self.assertFalse((await self.native())["profiles"])

    async def test_origin_survives_both_editors_and_both_grants_are_required(self):
        from fat_fish.communication.model import key
        from fat_fish.memory.gateway_runtime import _memory_search_source

        original = key(key("qq", "fixture", "bot", "private", "peer", "dm"), "peer")
        editor = key("dashboard-owner", "fixture")
        self.page.dashboard_scope = lambda: (self.scope, editor)
        grants = {original, editor}
        self.runtime.authorize_source = lambda ref, principal: ref in grants and principal == self.scope.owner
        with self.runtime._db(True) as db:
            db.execute("UPDATE job SET authorization_ref=?", (original,))
        memory, = (await self.native("memories"))["items"]
        await self.native("memories/update", memory_id=memory["id"], field="content", value="我喜欢海豚")
        record = await self.detail()
        record["profile"]["basic"]["事实"] = "我喜欢海豹"
        await self.native("profiles/update", id=record["id"], profile=record["profile"])
        hits = await self.runtime.recall("海豹", (self.scope,))
        hit, = hits
        self.assertEqual(hit.recorded_platform, "qq")
        self.assertIn("管理面板更正，原记录平台：QQ", _memory_search_source(hit))
        for ref in (editor, original):
            grants.remove(ref)
            self.assertFalse(await self.runtime.evidence_active(hits))
            self.assertEqual(await self.runtime.recall("海豹", (self.scope,)), [])
            grants.add(ref)

    async def test_missing_legacy_origin_does_not_guess_platform(self):
        from fat_fish.communication.model import key
        from fat_fish.memory.gateway_runtime import _memory_search_source

        editor = key("dashboard-owner", "fixture")
        self.page.dashboard_scope = lambda: (self.scope, editor)
        self.runtime.authorize_source = lambda ref, principal: ref in {"verified", editor}
        record = await self.detail()
        record["profile"]["basic"]["事实"] = "我喜欢海豹"
        await self.native("profiles/update", id=record["id"], profile=record["profile"])
        hit, = await self.runtime.recall("海豹", (self.scope,))
        self.assertIsNone(hit.recorded_platform)
        self.assertEqual(_memory_search_source(hit), "管理面板更正，原记录平台无法确认")

    async def test_legacy_upgrade_requires_exact_source_and_preserves_extraction(self):
        from fat_fish.communication.model import key

        original = key(key("lark", "fixture", "bot", "private", "peer", "dm"), "peer")
        editor = key("dashboard-owner", "fixture")
        self.page.dashboard_scope = lambda: (self.scope, editor)
        self.runtime.authorize_source = lambda ref, principal: ref in {"verified", original, editor}
        old, = (await self.call("memories"))["items"]
        record = await self.detail()
        record["profile"]["basic"]["事实"] = "我喜欢海豚"
        await self.native("profiles/update", id=record["id"], profile=record["profile"])
        # A real upgrade runs before the cleanup worker starts. Stop it before
        # restoring the hidden row or it can delete the fixture during migration.
        await self.runtime.close()
        with self.runtime._db(True) as db:
            db.execute("UPDATE job SET kind='chat', authorization_ref=? WHERE operation=?",
                       (original, old["operation"]))
            db.execute("INSERT OR REPLACE INTO publication(scope,memory,operation,direct,visible) VALUES(?,?,?,0,0)",
                       (self.scope.namespace, old["id"], old["operation"]))
        await self.runtime.start()
        hit, = await self.runtime.recall("海豚", (self.scope,))
        self.assertIsNone(hit.recorded_platform)
        self.assertEqual(hit.extraction_platform, "lark")
