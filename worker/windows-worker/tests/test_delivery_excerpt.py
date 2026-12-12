from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from fat_fish_worker.document_text import delivery_excerpt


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
        self.assertEqual(600, len(self.word("文" * 900)))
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
