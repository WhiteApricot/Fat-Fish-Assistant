"""Extract searchable text from bounded, already-open local files."""
from io import BytesIO
from pathlib import Path
import re
from xml.etree import ElementTree
from zipfile import ZipFile, BadZipFile

OFFICE = {
    ".docx": re.compile(r"word/(document|header\d+|footer\d+|footnotes|endnotes)\.xml"),
    ".pptx": re.compile(r"ppt/(slides/slide|notesSlides/notesSlide)\d+\.xml"),
    ".xlsx": re.compile(r"xl/(sharedStrings|worksheets/sheet\d+)\.xml"),
}
DOCUMENTS = set(OFFICE) | {".pdf"}
TEXT = {".py", ".ps1", ".r", ".jl", ".js", ".c", ".cpp", ".cs", ".go", ".h", ".hpp",
        ".java", ".kt", ".lua", ".php", ".rb", ".rs", ".sh", ".sql", ".ts", ".md", ".rst",
        ".txt", ".ipynb", ".log", ".jsonl", ".csv", ".out", ".json", ".tsv", ".tex", ".yaml",
        ".yml", ".xml", ".html", ".toml", ".ini"}
MAX_TEXT = 512 * 1024


def _office(stream, suffix):
    remaining = 24 * 1024 * 1024
    with ZipFile(stream) as archive:
        for entry in archive.infolist():
            if not OFFICE[suffix].fullmatch(entry.filename):
                continue
            remaining -= entry.file_size
            if remaining < 0:
                raise ValueError("oversized document")
            data = archive.read(entry)
            if b"<!DOCTYPE" in data or b"\x00" in data:
                raise ValueError("unsupported XML")
            for event, elem in ElementTree.iterparse(BytesIO(data), events=("end",)):
                tag = elem.tag.rsplit("}", 1)[-1]
                if tag in {"t", "v"} and elem.text:
                    yield elem.text
                if tag in {"p", "si", "c", "br"}:
                    yield "\n"
                elem.clear()


def _pdf(stream):
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError
    try:
        doc = PdfReader(stream)
        if doc.is_encrypted:
            return
        for page in doc.pages:
            yield (page.extract_text() or "") + "\n"
    except PyPdfError as exc:
        raise ValueError("unreadable PDF") from exc


def extract(stream, suffix, size):
    """Return text and whether the document exceeded the per-file budget."""
    if suffix not in DOCUMENTS:
        data = stream.read(MAX_TEXT)
        if size > MAX_TEXT:
            stream.seek(-MAX_TEXT // 2, 2)
            data = data[:MAX_TEXT // 2] + b"\n" + stream.read(MAX_TEXT // 2)
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            return data.decode("utf-16", "replace"), size > MAX_TEXT
        if b"\0" in data:
            return "", False
        try:
            return data.decode("utf-8-sig"), size > MAX_TEXT
        except UnicodeDecodeError:
            return data.decode("gb18030", "replace"), size > MAX_TEXT
    if size > 32 * 1024 * 1024:
        return "", True
    try:
        parts = _office(stream, suffix) if suffix in OFFICE else _pdf(stream)
        result, length = [], 0
        for part in parts:
            result.append(part)
            length += len(part)
            if length >= MAX_TEXT:
                return "".join(result)[:MAX_TEXT], True
        return "".join(result), False
    except (BadZipFile, ElementTree.ParseError, ValueError, RuntimeError, KeyError, ImportError, OSError):
        return "", True


def delivery_excerpt(artifacts, artifact):
    """Read the transfer copy without reopening the original user path."""
    try:
        suffix = Path(artifact["filename"]).suffix.lower()
        if suffix not in TEXT and suffix not in DOCUMENTS:
            return ""
        with artifacts.path(artifact["artifact_id"]).open("rb") as stream:
            text, _ = extract(stream, suffix, artifact["size"])
        text = text.strip()[:2048]
        if "\x00" in text or re.search(
                r"password|passwd|token|secret|api[_ -]?key|cookie|authorization|private key|"
                r"bearer |sk-|gh[pousr]_|密码|口令|验证码|密钥|令牌|身份证|手机号|银行卡", text, re.I):
            return ""
        return text[:600]
    except Exception:
        # A malformed document must not prevent delivery of the original.
        return ""
