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
