"""Trusted previews of the exact content approved for public publication."""

from io import BytesIO
import os
from pathlib import Path
from xml.sax.saxutils import escape

from fat_fish.external_platform.publication_word import WordPublicationBody


PREVIEW_MIME = {
    "pdf": "application/pdf",
    "word": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


def render_publication_preview(directory, text, format, *, image=None, editable: WordPublicationBody | None = None):
    """Render locally. Missing optional renderers are handled by the caller."""
    from fat_fish.external_platform.image_publication import unpack_images

    pictures = unpack_images(image)
    if image is not None and not pictures:
        raise ValueError("Invalid preview images")
    directory = Path(directory)
    if format == "pdf":
        path = directory / "bilibili-preview.pdf"
        _pdf(path, text, pictures)
    elif format == "word":
        path = directory / "bilibili-preview.docx"
        _word(path, text, pictures, editable)
    else:
        raise ValueError("Unsupported publication preview format")
    if not 0 < path.stat().st_size <= (5 * 1024 * 1024 if image else 256 * 1024):
        raise ValueError("Publication preview exceeds the file size budget")
    return path


def _pdf(path, text, pictures):
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfbase.ttfonts import TTFont, TTFError
    from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer

    # The predefined CJK font covers our default Chinese UI. Characters that
    # require supplementary planes use the full native text preview instead.
    if any(ord(char) > 0xFFFF for char in text):
        raise ValueError("Publication preview needs native text for supplementary characters")
    font = "STSong-Light"
    system_fonts = os.getenv("SystemRoot") if os.name == "nt" else None
    if system_fonts:
        try:
            pdfmetrics.registerFont(TTFont("SimSun", str(Path(system_fonts) / "Fonts" / "simsun.ttc")))
            font = "SimSun"
        except (OSError, TTFError):
            pass
    if font == "STSong-Light":
        pdfmetrics.registerFont(UnicodeCIDFont(font))
    style = ParagraphStyle("Publication", fontName=font, fontSize=11, leading=16, wordWrap="CJK")
    content = [Paragraph(escape(line).replace(" ", "&#160;"), style) if line else Spacer(1, 10)
               for line in text.split("\n")]
    for picture in pictures:
        width, height = _print_size(picture)
        content.append(Image(BytesIO(picture), width=width, height=height))
    SimpleDocTemplate(str(path), pagesize=A4, title="Bilibili publication preview").build(content)


def _word(path, text, pictures, editable):
    from docx import Document
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Pt

    document = Document()
    normal = document.styles["Normal"]
    normal.font.name = "宋体"
    normal.element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), "宋体")
    if editable is None:
        for line in text.split("\n"):
            document.add_paragraph(line)
    else:
        if editable.before + editable.body + editable.after != text:
            raise ValueError("Editable Word body does not match the complete preview")
        for line in editable.before.removesuffix("\n").splitlines():
            document.add_paragraph(line)
        section = OxmlElement("w:sdt")
        properties = OxmlElement("w:sdtPr")
        title = OxmlElement("w:alias")
        title.set(qn("w:val"), "动态正文")
        properties.append(title)
        tag = OxmlElement("w:tag")
        tag.set(qn("w:val"), editable.tag)
        properties.append(tag)
        lock = OxmlElement("w:lock")
        lock.set(qn("w:val"), "sdtLocked")
        properties.append(lock)
        body = OxmlElement("w:sdtContent")
        section.extend([properties, body])
        for line in editable.body.split("\n"):
            body.append(document.add_paragraph(line)._p)
        document._body._body.insert_element_before(section, "w:sectPr")
        for line in editable.after.removeprefix("\n").splitlines():
            document.add_paragraph(line)
    for picture in pictures:
        width, height = _print_size(picture)
        document.add_picture(BytesIO(picture), width=Pt(width), height=Pt(height))
    document.save(path)


def _print_size(image):
    from fat_fish.external_platform.image_publication import image_description

    asset = image_description(image)
    if asset is None:
        raise ValueError("Invalid preview image")
    width, height = asset["width"], asset["height"]
    scale = min(420 / width, 500 / height)
    return width * scale, height * scale
