"""Trusted previews of the exact content approved for public publication."""

from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape


PREVIEW_MIME = {
    "pdf": "application/pdf",
    "word": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


def render_publication_preview(directory, text, format, *, image=None):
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
        _word(path, text, pictures)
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
    from reportlab.platypus import Image, Paragraph, SimpleDocTemplate, Spacer

    # The predefined CJK font covers our default Chinese UI. Characters that
    # require supplementary planes use the full native text preview instead.
    if any(ord(char) > 0xFFFF for char in text):
        raise ValueError("Publication preview needs native text for supplementary characters")
    font = "STSong-Light"
    pdfmetrics.registerFont(UnicodeCIDFont(font))
    style = ParagraphStyle("Publication", fontName=font, fontSize=11, leading=16, wordWrap="CJK")
    content = [Paragraph(escape(line).replace(" ", "&#160;"), style) if line else Spacer(1, 10)
               for line in text.split("\n")]
    for picture in pictures:
        width, height = _print_size(picture)
        content.append(Image(BytesIO(picture), width=width, height=height))
    SimpleDocTemplate(str(path), pagesize=A4, title="Bilibili publication preview").build(content)


def _word(path, text, pictures):
    from docx import Document
    from docx.shared import Pt

    document = Document()
    for line in text.split("\n"):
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
