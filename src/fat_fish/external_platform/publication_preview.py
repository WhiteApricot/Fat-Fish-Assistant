"""Trusted file previews of the exact text approved for public publication."""

from pathlib import Path
from xml.sax.saxutils import escape


PREVIEW_MIME = {
    "pdf": "application/pdf",
    "word": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


def render_publication_preview(directory, text, format):
    """Render locally. Missing optional renderers are handled by the caller."""
    directory = Path(directory)
    if format == "pdf":
        path = directory / "bilibili-preview.pdf"
        _pdf(path, text)
    elif format == "word":
        path = directory / "bilibili-preview.docx"
        _word(path, text)
    else:
        raise ValueError("Unsupported publication preview format")
    if not 0 < path.stat().st_size <= 256 * 1024:
        raise ValueError("Publication preview exceeds the file size budget")
    return path


def _pdf(path, text):
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

    # The predefined CJK font covers our default Chinese UI. Characters that
    # require supplementary planes use the full native text preview instead.
    if any(ord(char) > 0xFFFF for char in text):
        raise ValueError("Publication preview needs native text for supplementary characters")
    font = "STSong-Light"
    pdfmetrics.registerFont(UnicodeCIDFont(font))
    style = ParagraphStyle("Publication", fontName=font, fontSize=11, leading=16, wordWrap="CJK")
    content = [Paragraph(escape(line).replace(" ", "&#160;"), style) if line else Spacer(1, 10)
               for line in text.split("\n")]
    SimpleDocTemplate(str(path), pagesize=A4, title="Bilibili publication preview").build(content)


def _word(path, text):
    from docx import Document

    document = Document()
    for line in text.split("\n"):
        document.add_paragraph(line)
    document.save(path)
