"""Read only the version-bound editable body of an FFA Word publication preview."""

from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
import json
import re
from xml.etree import ElementTree
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile

from fat_fish.external_platform.bili_plain_text import bili_plain_text
from fat_fish.memory.experience import contains_secret


MAX_PUBLICATION_WORD_BYTES = 5 * 1024 * 1024
_MAX_PACKAGE_BYTES = 16 * 1024 * 1024
_MAX_ENTRIES = 128
_MAX_DOCUMENT_XML = 256 * 1024
_MAX_RELATIONSHIP_XML = 64 * 1024
_WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_TYPES = "{http://schemas.openxmlformats.org/package/2006/content-types}"
_ACTIVE = {"oleobject", "object", "control", "fldchar", "fldsimple", "instrtext", "altchunk",
           "attachedtemplate", "movie", "subdoc"}
_ACTIVE_PARTS = ("oleobject", "activex", "vbaproject", "macroenabled", "attachedtemplate", "afchunk")
_NON_BODY = re.compile(
    r"(?m)^\s*(?:/(?:confirm|cancel|bili|revise)(?=\s|$)"
    r"|发布账号\s+UID\s+\d+|请在\s*90\s*秒内发送\s*/confirm"
    r"|B\s*站动态完整(?:图文|文本)预览)",
    re.IGNORECASE,
)


def _binding(operation, version, digest):
    if (not isinstance(operation, str) or not 1 <= len(operation) <= 512
            or type(version) is not int or not 1 <= version < 2**63
            or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)):
        raise ValueError("Invalid Word preview binding")
    encoded = json.dumps([operation, version, digest], ensure_ascii=True, separators=(",", ":")).encode("ascii")
    return "ffa-publication-body-v1:" + sha256(encoded).hexdigest()


@dataclass(frozen=True)
class WordPublicationBody:
    operation: str
    version: int
    digest: str
    before: str
    body: str
    after: str

    @property
    def tag(self):
        return _binding(self.operation, self.version, self.digest)


def _part_xml(archive, entry, limit):
    if entry.file_size > limit:
        raise ValueError("Word metadata exceeds the size limit")
    with archive.open(entry) as member:
        raw = member.read(limit + 1)
    if len(raw) > limit or b"\x00" in raw:
        raise ValueError("Invalid Word XML part")
    try:
        source = raw.decode("utf-8-sig")
        if "<!DOCTYPE" in source or "<!ENTITY" in source:
            raise ValueError("Word XML declarations are unsupported")
        return ElementTree.fromstring(source)
    except (UnicodeDecodeError, ElementTree.ParseError) as error:
        raise ValueError("Malformed Word XML") from error


def _entries(archive):
    entries = archive.infolist()
    if len(entries) > _MAX_ENTRIES or sum(entry.file_size for entry in entries) > _MAX_PACKAGE_BYTES:
        raise ValueError("Word package exceeds the size limit")
    seen = set()
    result = {}
    for entry in entries:
        name = entry.filename
        folded = name.casefold().removesuffix("/")
        parts = folded.split("/")
        if (not parts or not name or name.startswith("/") or "\\" in name or ":" in name
                or {"", ".", ".."}.intersection(parts) or folded in seen
                or entry.flag_bits & 1
                or entry.compress_type not in {ZIP_STORED, ZIP_DEFLATED}
                or {"embeddings", "activex", "externallinks"}.intersection(parts)
                or folded.endswith(".bin")):
            raise ValueError("Unsupported member in Word preview")
        seen.add(folded)
        if entry.is_dir():
            # Word may add explicit folder records when saving an otherwise valid package.
            if entry.file_size:
                raise ValueError("Unexpected content in Word package directory")
            continue
        result[name] = entry
    if not {"[Content_Types].xml", "_rels/.rels", "word/document.xml"}.issubset(result):
        raise ValueError("Incomplete Word preview")
    return result


def _verify_package(archive, entries):
    content = _part_xml(archive, entries["[Content_Types].xml"], _MAX_RELATIONSHIP_XML)
    if content.tag != _TYPES + "Types" or not any(
        item.tag == _TYPES + "Override" and item.get("PartName") == "/word/document.xml"
        and item.get("ContentType") == "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
        for item in content
    ):
        raise ValueError("Expected a Word document without macros")
    for item in content:
        kind = item.get("ContentType", "").casefold()
        if any(denied in kind for denied in _ACTIVE_PARTS):
            raise ValueError("Active Word package content is unsupported")
    for name, entry in entries.items():
        if not name.casefold().endswith(".rels"):
            continue
        relations = _part_xml(archive, entry, _MAX_RELATIONSHIP_XML)
        if relations.tag != _REL + "Relationships":
            raise ValueError("Malformed Word relationship part")
        for relation in relations:
            target = relation.get("Target", "")
            kind = relation.get("Type", "").casefold()
            if (relation.tag != _REL + "Relationship" or relation.get("TargetMode", "Internal") != "Internal"
                    or not target or target.startswith("//") or ":" in target or "\\" in target
                    or any(denied in kind for denied in _ACTIVE_PARTS)):
                raise ValueError("External or active Word relationships are unsupported")


def _paragraph_text(paragraph):
    if paragraph.tag != _WORD + "p":
        raise ValueError("Only text paragraphs can be imported")
    text = []
    for block in paragraph:
        if block.tag in {_WORD + kind for kind in ("pPr", "bookmarkStart", "bookmarkEnd", "proofErr")}:
            continue
        if block.tag != _WORD + "r":
            raise ValueError("Accept tracked edits and keep only plain text inside the editable body")
        for part in block:
            kind = part.tag.removeprefix(_WORD)
            if kind == "rPr":
                continue
            if len(part):
                raise ValueError("Invalid Word text run")
            if kind == "t":
                text.append(part.text or "")
            elif kind == "tab":
                text.append("\t")
            elif kind in {"br", "cr"} and part.get(_WORD + "type", "textWrapping") == "textWrapping":
                text.append("\n")
            else:
                raise ValueError("Unsupported object or link in editable Word body")
    return "".join(text)


def read_publication_word_body(data, *, operation, version, digest):
    """Return the edited, plain text body. All publication state stays in the ledger."""
    tag = _binding(operation, version, digest)
    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_PUBLICATION_WORD_BYTES:
        raise ValueError("Word preview exceeds the file size limit")
    try:
        with ZipFile(BytesIO(data)) as archive:
            entries = _entries(archive)
            _verify_package(archive, entries)
            document = _part_xml(archive, entries["word/document.xml"], _MAX_DOCUMENT_XML)
    except (BadZipFile, RuntimeError, OSError) as error:
        raise ValueError("Invalid Word preview package") from error
    body = document.find(_WORD + "body")
    if document.tag != _WORD + "document" or body is None:
        raise ValueError("Invalid Word preview document")
    if any(node.tag.rsplit("}", 1)[-1].casefold() in _ACTIVE for node in document.iter()):
        raise ValueError("Active content in Word preview")
    controls = list(document.iter(_WORD + "sdt"))
    if len(controls) != 1 or controls[0] not in body:
        raise ValueError("Expected one editable publication body")
    section = controls[0]
    properties = section.find(_WORD + "sdtPr")
    contents = section.find(_WORD + "sdtContent")
    if properties is None or contents is None:
        raise ValueError("Missing editable publication body")
    tags = properties.findall(_WORD + "tag")
    if len(tags) != 1 or tags[0].get(_WORD + "val") != tag:
        raise ValueError("Word preview does not match the latest draft version")
    if any(node.tag in {_WORD + "vanish", _WORD + "webHidden"} for node in contents.iter()):
        raise ValueError("Hidden text cannot be imported")
    plain = bili_plain_text("\n".join(_paragraph_text(paragraph) for paragraph in contents))
    if not plain or len(plain.encode("utf-8")) > 1500 or contains_secret(plain) or _NON_BODY.search(plain):
        raise ValueError("Invalid text in editable publication body")
    return plain
