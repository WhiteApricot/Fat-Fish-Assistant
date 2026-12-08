from io import BytesIO
import importlib.util
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

from fat_fish.external_platform.publication_preview import WordPublicationBody, render_publication_preview
from fat_fish.external_platform.publication_word import MAX_PUBLICATION_WORD_BYTES, read_publication_word_body
from fat_fish.gateway.publication_attachment import is_returned_word_preview


VERSION = {"operation": "source-message-42", "version": 3, "digest": "a" * 64}
BEFORE = "B 站动态完整文本预览（公开，纯文本）\n发布账号 UID 42\n"
AFTER = "\n\n请在 90 秒内发送 /confirm 发布，或 /cancel 取消。"
MAIN_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def document_package(document, *, relationship="", extra=None):
    stream = BytesIO()
    with ZipFile(stream, "w", ZIP_DEFLATED) as bundle:
        bundle.writestr("[Content_Types].xml",
                        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                        f'<Override PartName="/word/document.xml" ContentType="{MAIN_TYPE}"/></Types>')
        bundle.writestr("_rels/.rels", f'<Relationships xmlns="{PKG_REL}">{relationship}</Relationships>')
        bundle.writestr("word/document.xml", document)
        for name, content in (extra or {}).items():
            bundle.writestr(name, content)
    return stream.getvalue()


def editable_xml(contents, *, tag=None):
    tag = tag or WordPublicationBody(**VERSION, before=BEFORE, body="草稿", after=AFTER).tag
    return (f'<w:document xmlns:w="{W}"><w:body>'
            '<w:p><w:r><w:t>发布账号 UID 42</w:t></w:r></w:p>'
            f'<w:sdt><w:sdtPr><w:tag w:val="{tag}"/></w:sdtPr>'
            f'<w:sdtContent>{contents}</w:sdtContent></w:sdt>'
            '<w:p><w:r><w:t>/confirm</w:t></w:r></w:p>'
            '</w:body></w:document>')


def paragraph(text):
    return f"<w:p><w:r><w:t>{escape(text)}</w:t></w:r></w:p>"


class WordPublicationTests(unittest.TestCase):
    def test_recognizes_feishu_filename_projection_only_for_native_return(self):
        class File(SimpleNamespace):
            pass

        class Plain(SimpleNamespace):
            pass

        preview = File(name="bilibili-preview.docx")
        self.assertTrue(is_returned_word_preview([preview], preview.name, projects_filename=True))
        self.assertTrue(is_returned_word_preview([preview], ""))
        self.assertFalse(is_returned_word_preview([preview], preview.name))
        self.assertFalse(is_returned_word_preview([Plain(text=preview.name), preview], preview.name,
                                                  projects_filename=True))
        self.assertFalse(is_returned_word_preview([File(name="other.docx")], "other.docx",
                                                  projects_filename=True))
        self.assertFalse(is_returned_word_preview([preview, preview], "", projects_filename=True))

    def test_reads_visible_body_only_with_line_breaks_and_version_binding(self):
        xml = editable_xml(paragraph("一") + '<w:p><w:r><w:t>二</w:t><w:br/><w:t>三</w:t></w:r></w:p>')
        data = document_package(xml)
        self.assertEqual(read_publication_word_body(data, **VERSION), "一\n二\n三")
        for changed in ({"version": 4}, {"operation": "another-task"}, {"digest": "b" * 64}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                read_publication_word_body(data, **{**VERSION, **changed})

    def test_rejects_active_external_and_unapproved_content(self):
        body = editable_xml(paragraph("新的正文"))
        cases = [
            document_package(body, relationship='<Relationship Id="x" Type="hyperlink" TargetMode="External" Target="https://example.invalid/attachment"/>'),
            document_package(body, relationship='<Relationship Id="x" Type="oleObject" Target="embedded.xml"/>'),
            document_package(body, extra={"word/embeddings/other.xml": "opaque"}),
            document_package('<!DOCTYPE foo [<!ENTITY secret "不应出现">]>' + body),
            document_package(body.replace("</w:body>", "<w:object/></w:body>")),
            document_package(editable_xml('<w:p><w:hyperlink w:anchor="target"><w:r><w:t>链接</w:t></w:r></w:hyperlink></w:p>')),
            document_package(editable_xml('<w:p><w:r><w:rPr><w:vanish/></w:rPr><w:t>隐藏内容</w:t></w:r></w:p>')),
            document_package(editable_xml('<w:p><w:ins><w:r><w:t>修改跟踪</w:t></w:r></w:ins></w:p>')),
            document_package(editable_xml(paragraph("/confirm"))),
            document_package(editable_xml(paragraph("发布账号 UID 42"))),
            document_package(editable_xml(paragraph("甲" * 501))),
        ]
        for index, data in enumerate(cases):
            with self.subTest(index=index), self.assertRaises(ValueError):
                read_publication_word_body(data, **VERSION)

    def test_rejects_unscoped_damaged_and_oversized_uploads(self):
        plain = document_package(f'<w:document xmlns:w="{W}"><w:body>{paragraph("纯正文")}</w:body></w:document>')
        over_xml = document_package(editable_xml(paragraph("甲" * (96 * 1024))))
        duplicate_control = editable_xml(paragraph("甲")).replace("</w:body>", "<w:sdt/></w:body>")
        for data in (plain, over_xml, document_package(duplicate_control), b"not a ZIP",
                     b"0" * (MAX_PUBLICATION_WORD_BYTES + 1)):
            with self.assertRaises(ValueError):
                read_publication_word_body(data, **VERSION)

    def test_word_resave_accepts_empty_directories_without_relaxing_package_checks(self):
        body = editable_xml(paragraph("保存后的正文"))
        folders = {name: b"" for name in ("_rels/", "customXml/", "word/", "word/_rels/", "word/theme/")}
        self.assertEqual(read_publication_word_body(document_package(body, extra=folders), **VERSION), "保存后的正文")
        for name, content in (("word/theme/", b"extra contents"), ("word/../", b""),
                              ("word/embeddings/", b""), ("WORD/", b"")):
            with self.subTest(name=name), self.assertRaises(ValueError):
                read_publication_word_body(document_package(body, extra={**folders, name: content}), **VERSION)

    @unittest.skipUnless(importlib.util.find_spec("docx"), "Word renderer is optional")
    def test_generated_word_preview_restores_only_edited_body(self):
        from PIL import Image

        from fat_fish.external_platform.image_publication import pack_images

        def picture(color):
            stream = BytesIO()
            Image.new("RGB", (4, 4), color).save(stream, format="PNG")
            return stream.getvalue()

        first, second = picture("red"), picture("blue")
        original = WordPublicationBody(**VERSION, before=BEFORE, body="原来的正文", after=AFTER)
        with tempfile.TemporaryDirectory() as directory:
            preview = render_publication_preview(Path(directory), BEFORE + original.body + AFTER, "word",
                                                 editable=original, image=pack_images((first, second)))
            with ZipFile(preview) as bundle:
                self.assertIn('w:eastAsia="宋体"'.encode(), bundle.read("word/styles.xml"))
                self.assertEqual(bundle.read("word/media/image1.png"), first)
                self.assertEqual(bundle.read("word/media/image2.png"), second)
                edited = BytesIO()
                with ZipFile(edited, "w", ZIP_DEFLATED) as output:
                    for part in bundle.namelist():
                        data = bundle.read(part)
                        if part == "word/document.xml":
                            data = data.replace("原来的正文".encode(), "改完的正文".encode())
                            data = data.replace(b"UID 42", b"UID 999")
                        if part == "word/media/image1.png":
                            data = b"uploaded media is not publication evidence"
                        output.writestr(part, data)
            self.assertEqual(read_publication_word_body(edited.getvalue(), **VERSION), "改完的正文")
            with self.assertRaises(ValueError):
                render_publication_preview(Path(directory), "不同正文", "word", editable=original)


if __name__ == "__main__":
    unittest.main()
