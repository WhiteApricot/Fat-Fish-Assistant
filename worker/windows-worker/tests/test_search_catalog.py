"""Offline end-to-end search using real containers and a simulated DSH tool loop."""
import asyncio
from datetime import date, datetime, time, timedelta
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from zipfile import ZipFile

from fat_fish_worker.policy import WorkError
from fat_fish_worker.project_search import lookup


class FileSearchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.course = self.root / "研究生课程" / "第五周"
        self.course.mkdir(parents=True)
        self.config = {"project_search": {"projects": {"lab": str(self.root)}}}
        self.runtime = SimpleNamespace(state=self.root, config=self.config, _thread=asyncio.to_thread,
            artifacts=SimpleNamespace(publish_stream=lambda stream, *_: stream.read()))
        self.context = SimpleNamespace(live=lambda: True, request=AsyncMock())

    async def get(self, query, **options):
        self.context.params = dict(operation="get", project="lab", query=query, **options)
        return (await lookup(self.runtime, self.context, 100))["artifact"]

    async def test_office_text_with_location_extension_and_date(self):
        today = date.today().isoformat()
        for suffix, part in ((".docx", "word/document.xml"), (".pptx", "ppt/slides/slide1.xml"),
                             (".xlsx", "xl/sharedStrings.xml")):
            with self.subTest(suffix=suffix):
                target = self.course / ("资料" + suffix)
                with ZipFile(target, "w") as doc:
                    doc.writestr(part, "<p><t>贾宝</t><t>玉与薛宝钗</t></p>")
                (self.root / target.name).write_bytes(target.read_bytes())
                content = await self.get("贾宝玉 薛宝钗", location="研究生 第五", extensions=[suffix],
                                         date_from=today, date_to=today)
                self.assertEqual(content, target.read_bytes())
        self.context.request.assert_not_called()

    async def test_log_tail_and_yesterday(self):
        target = self.course / "epoch50.log"
        target.write_bytes(b"x" * 600000 + b"\ntraining finished")
        previous = date.today() - timedelta(days=1)
        stamp = datetime.combine(previous, time(12)).timestamp()
        os.utime(target, (stamp, stamp))
        (self.course / "epoch51.log").write_text("training finished")
        self.context.request.return_value = True
        self.assertEqual(await self.get("training finished", date="yesterday", extensions=[".log"]),
                         target.read_bytes())

    async def test_pdf_text(self):
        from pypdf import PdfWriter
        from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
        output = self.course / "handout.pdf"
        writer = PdfWriter()
        page = writer.add_blank_page(width=250, height=200)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                 NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
        stream = DecodedStreamObject()
        stream.set_data(b"BT /F1 12 Tf 10 100 Td (bicycle mobility) Tj ET")
        page[NameObject("/Contents")] = writer._add_object(stream)
        writer.write(str(output))
        self.assertEqual(await self.get("bicycle mobility"), output.read_bytes())

    async def test_dsh_tools_scope_question_and_verified_selection(self):
        target = self.course / "chapter.txt"
        target.write_text("Mars has two moons.\napi_key = SECRET_VALUE\n", encoding="utf8")
        (self.root / "outside.txt").write_text("Mars too")
        (self.course / ".secret.txt").write_text("Mars too")
        (self.course / "unrelated.txt").write_text("Saturn")
        self.config["engines"] = {"dsh": {"enabled": True}}
        self.context.request.return_value = "火星"

        async def search(config, cwd, goal, mode, context, state, *, tools):
            self.assertEqual((config["_effort"], mode), ("off", "background"))
            self.assertIn("第四颗", goal)
            self.assertIn("第五周", await tools.invoke("browse", {"keyword": ""}))
            self.assertEqual(await tools.invoke("search_files", {"folder": "", "keyword": "火星"}), "[]")
            await context.request("waiting_input", {"prompt": "哪颗行星？"})
            rows = json.loads(await tools.invoke("search_files", {"folder": "", "keyword": "Mars"}))
            self.assertEqual(len(rows), 1)
            key = rows[0]["id"]
            excerpt = await tools.invoke("read_excerpt", {"id": key, "keyword": "Mars"})
            self.assertNotIn("SECRET_VALUE", excerpt)
            self.assertIn("moons", excerpt)
            with self.assertRaises(WorkError):
                await tools.invoke("select_files", {"ids": ["../outside.txt"]})
            await tools.invoke("select_files", {"ids": [key]})

        with patch("fat_fish_worker.search_agent.run_dsh", side_effect=search) as run:
            with self.assertRaisesRegex(WorkError, "target_missing"):
                await self.get("第四颗", location="第五周")
            run.assert_not_called()
            self.config["project_search"]["semantic_search"] = True
            self.assertEqual(await self.get("第四颗", location="第五周"), target.read_bytes())
            self.context.request.assert_awaited_once()
            self.assertEqual(await self.get("chapter.txt"), target.read_bytes())
            run.assert_awaited_once()

    async def test_semantic_search_keeps_long_titles_but_hides_tokens(self):
        title = "unit-7-environmental-engineering"
        target = self.course / (title + ".md")
        target.write_text("Environmental Engineering\n" + title)
        for stem in ("a" * 32, "api-key-" + title, "sk-" + "a" * 32,
                     "01234567-89ab-cdef-0123-456789abcdef"):
            (self.course / (stem + ".md")).write_text("unrelated")
        self.config["engines"] = {"dsh": {"enabled": True}}
        self.config["project_search"]["semantic_search"] = True

        async def search(*args, tools):
            rows = json.loads(await tools.invoke("search_files", {"folder": "", "keyword": ""}))
            self.assertEqual(len(rows), 1)
            self.assertTrue(rows[0]["file"].endswith(target.name))
            key = rows[0]["id"]
            excerpt = await tools.invoke("read_excerpt", {"id": key, "keyword": ""})
            self.assertIn("Engineering", excerpt)
            self.assertNotIn(title, excerpt)
            await tools.invoke("select_files", {"ids": [key]})

        with patch("fat_fish_worker.search_agent.run_dsh", side_effect=search):
            self.assertEqual(await self.get("环境工程"), target.read_bytes())
