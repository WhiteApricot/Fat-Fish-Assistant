from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from fat_fish_worker.document_text import delivery_excerpt, delivery_evidence, MAX_TEXT


class WorkDocumentContext(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.copy = Path(folder.name) / "artifact.bin"

    def path(self, ident):
        return self.copy

    def excerpt(self, filename):
        return delivery_excerpt(self, {"filename": filename, "artifact_id": "test", "size": self.copy.stat().st_size})

    def word(self, content):
        with ZipFile(self.copy, "w") as archive:
            archive.writestr("word/document.xml",
                             '<document xmlns="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                             f'<body><p><r><t>会议</t></r><r><t>记录</t></r></p>'
                             f'<tbl><tr><tc><p><r><t>{content}</t></r></p></tc></tr></tbl></body></document>')
        return self.excerpt("报告.DOCX")

    def test_word_runs_tables_and_limits(self):
        self.assertEqual("会议记录\n出席人员", self.word("出席人员"))
        self.assertEqual("会议记录\n" + "文" * 900, self.word("文" * 900))
        self.assertEqual("", self.word("文" * 900 + " password=abcdef123456789"))
        self.copy.write_text("print(42)", encoding="utf8")
        self.assertEqual("print(42)", self.excerpt("script.py"))

    def test_invalid_archive_or_xml(self):
        self.copy.write_bytes(b"invalid")
        self.assertEqual("", self.excerpt("broken.docx"))
        self.assertEqual("", self.word("<"))

    def test_slide_text(self):
        with ZipFile(self.copy, "w") as archive:
            for n in (2, 10):
                archive.writestr(f"ppt/slides/slide{n}.xml",
                                 '<p xmlns="http://schemas.openxmlformats.org/drawingml/2006/main">'
                                 f'<r><t>Slide {n}</t></r></p>')
        self.assertEqual("Slide 2\nSlide 10", self.excerpt("talk.pptx"))

    def evidence(self, content):
        self.copy.write_bytes(content)
        return delivery_evidence(self, {"filename": "report.txt", "artifact_id": "test", "size": len(content)})

    def test_complete_and_bounded_evidence(self):
        text = "第一行\r\n" + "文" * 4091
        self.assertEqual(self.evidence(text.encode()), {
            "file_excerpt": text, "file_complete": True, "file_chars": 4096, "file_lines": 2})
        longer = self.evidence((text + "\n最后一行").encode())
        self.assertFalse(longer["file_complete"])
        self.assertEqual(4101, longer["file_chars"])
        self.assertEqual(3, longer["file_lines"])
        self.assertEqual(4096, len(longer["file_excerpt"]))
        self.assertIn("中间内容已省略", longer["file_excerpt"])
        self.assertTrue(longer["file_excerpt"].endswith("最后一行"))

    def test_large_multibyte_copy_never_invents_total(self):
        for encoding in ("utf-8", "utf-16"):
            evidence = self.evidence(("首" + "文" * MAX_TEXT + "尾").encode(encoding))
            self.assertFalse(evidence["file_complete"])
            self.assertIsNone(evidence["file_chars"])
            self.assertIsNone(evidence["file_lines"])
            self.assertTrue(evidence["file_excerpt"].startswith("首文"))
            self.assertTrue(evidence["file_excerpt"].endswith("文尾"))

    def test_suppression_applies_beyond_former_2048_byte_scan(self):
        for data in [b"x" * 3000 + b"password=abc", b"x" * MAX_TEXT + b"private key", b"\0abc"]:
            self.assertEqual(self.evidence(data), {
                "file_excerpt": "", "file_complete": False, "file_chars": None, "file_lines": None})
