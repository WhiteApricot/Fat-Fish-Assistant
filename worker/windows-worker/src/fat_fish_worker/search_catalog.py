"""Single snapshot for local search and read-only DSH exploration."""
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import os
from pathlib import Path
import re
import stat
from difflib import get_close_matches

from . import files, search_tools
from .document_text import DOCUMENTS, TEXT, extract
from .policy import WorkError, reparse

IGNORED = {".git", ".venv", "venv", "node_modules", "__pycache__", ".tox", ".cache"}
# Match numbered identifiers across separators and zero-padding, without
# interpreting language, file category or extension from domain terminology.
_NUMBERED = re.compile(r"([^\W\d_]+)[ _.-]*([0-9]+)(\.[A-Za-z0-9_+-]{1,16})?")


def numbered_token(value):
    if match := _NUMBERED.fullmatch(value.casefold()):
        digits = match[2].lstrip("0") or "0"
        return (re.compile(r"(?<![a-z0-9])" + re.escape(match[1]) + r"[\s_:=.-]*0*" + digits + r"(?!\d)"),
                match[3])
    return None, None


def walk(root, depth, budget, scan=None):
    fast = search_tools.fd_walk(root, depth, budget, scan, IGNORED)
    if fast is not None:
        yield from fast
        return
    for folder, dirs, names in os.walk(root):
        folder = Path(folder)
        if scan is not None and (len(names) > budget[0] or not budget[0]):
            scan["incomplete"] = True
        if not budget[0]:
            return
        children = sorted(n for n in dirs if n.casefold() not in IGNORED and not reparse(folder / n))
        if len(folder.relative_to(root).parts) >= depth:
            if children and scan is not None:
                scan["incomplete"] = True
            children = []
        dirs[:] = children
        yield folder, names[:budget[0]]
        budget[0] = max(0, budget[0] - len(names) - 1)


def identity(path):
    s = path.stat()
    return s.st_ino, s.st_dev, s.st_mtime_ns, s.st_size


def filters(params):
    try:
        day = params.get("date")
        day = date.today() - timedelta(days=1) if day == "yesterday" else date.fromisoformat(day) if day else None
        start = date.fromisoformat(params["date_from"]) if "date_from" in params else day
        end = date.fromisoformat(params["date_to"]) if "date_to" in params else day
        if (start and end and start > end) or (day and (start != day or end != day)):
            raise ValueError
        extensions = params.get("extensions", [])
        if not isinstance(extensions, list) or len(extensions) > 8:
            raise ValueError
        if any(not re.fullmatch(r"\.?[a-zA-Z0-9][a-zA-Z0-9_+-]{0,15}", ext) for ext in extensions):
            raise ValueError
        location = params.get("location", "")
        if not isinstance(location, str) or len(location) > 260:
            raise ValueError
        return start, end, {"." + ext.lower().lstrip(".") for ext in extensions}, location
    except (TypeError, ValueError):
        raise WorkError("invalid_argument") from None


def literals(text):
    terms = re.split(r"[\s,，、;；]+", text.strip().casefold())
    return [term for term in terms if term]


def patterns(words):
    for word in dict.fromkeys(words):
        literal = re.escape(word.casefold())
        if re.fullmatch("[a-z_][a-z_0-9]*", literal):
            literal = r"(?<![a-z0-9_])" + literal + r"(?![a-z0-9_])"
        yield re.compile(literal)


@dataclass(frozen=True)
class Entry:
    root: Path
    path: Path
    version: tuple
    modified: datetime

    @property
    def label(self):
        return f"{self.root.name}/{self.path.relative_to(self.root).as_posix()}"

    def result(self, score):
        return score, self.root, self.path, self.version, self.modified


class Catalog:
    def __init__(self, roots, authorized, params, live, scan):
        self.live, self.scan = live, scan
        self.cache = OrderedDict()
        self.entries = []
        self.readable = []
        self.remaining = 512
        start, end, extensions, location = filters(params)
        query = params.get("query", "")
        hint = params.get("filename_hint")
        if hint is not None and (not isinstance(hint, str) or not 1 <= len(hint) <= 120
                                 or not hint.isprintable() or any(c in hint for c in '/\\:*?"<>|')):
            raise WorkError("invalid_argument")
        self.hint = hint.casefold() if hint else ""
        self.token, suffix_filter = numbered_token(self.hint or query)
        if not hint and suffix_filter:
            self.token = None
        if hint:
            suffix_filter = Path(self.hint).suffix
        self.terms = params.get("terms", [])
        if (not isinstance(self.terms, list) or len(self.terms) > 6 or
                any(not isinstance(t, str) or not t.strip() or len(t) > 48 for t in self.terms)):
            raise WorkError("invalid_argument")
        location_words = literals(location.replace("\\", " ").replace("/", " "))
        seen, budget = set(), [30000]
        for root in sorted(roots, key=lambda r: -len(r.parts)):
            granted = any(root.is_relative_to(base) for base in authorized)
            for folder, names in walk(root, 12, budget, scan):
                if not live():
                    raise WorkError("permission_denied")
                if not all(word in str(folder).casefold() for word in location_words):
                    continue
                for name in names:
                    item = folder / name
                    suffix = item.suffix.casefold()
                    if item in seen or (extensions and suffix not in extensions):
                        continue
                    if suffix_filter and suffix != suffix_filter:
                        continue
                    try:
                        if reparse(item) or not item.is_file():
                            continue
                        version = identity(item)
                        modified = datetime.fromtimestamp(version[2] / 1e9)
                    except (OSError, ValueError, OverflowError):
                        continue
                    if start and modified.date() < start or end and modified.date() > end:
                        continue
                    seen.add(item)
                    entry = Entry(root, item, version, modified)
                    self.entries.append(entry)
                    if granted and not any(part.startswith(".") for part in item.relative_to(root).parts):
                        self.readable.append(entry)
        self.readable.sort(key=lambda e: e.modified, reverse=True)

    def read(self, entry):
        if not self.live():
            raise WorkError("permission_denied")
        if entry in self.cache:
            return self.cache[entry]
        suffix = entry.path.suffix.casefold()
        if suffix not in TEXT and suffix not in DOCUMENTS:
            return ""
        if not self.remaining:
            self.scan["incomplete"] = True
            return ""
        self.remaining -= 1
        try:
            root = entry.root
            _, path = files._combined({"roots": {"project": str(root)}}, "project",
                                      entry.path.relative_to(root).as_posix())
            with files.locked_parent(root, path), files._safe_read(path) as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or identity(path) != entry.version:
                    return ""
                text, incomplete = extract(stream, suffix, info.st_size)
                if incomplete:
                    self.scan["incomplete"] = True
        except (OSError, UnicodeError, WorkError):
            return ""
        if len(self.cache) >= 24:
            self.cache.popitem(last=False)
        self.cache[entry] = text
        return text

    def local(self, query):
        query = query.strip().casefold()
        token = self.token
        matches = []
        for e in self.entries:
            relative = e.path.relative_to(e.root).as_posix().casefold()
            if query and query in (relative, e.path.name.casefold()):
                matches.append(e.result(5))
            elif self.hint and self.hint == e.path.name.casefold():
                matches.append(e.result(4))
            elif (token and token.search(relative)) or (not token and query and query in relative):
                matches.append(e.result(4))
            elif not query and not self.terms:
                matches.append(e.result(1))
        if matches:
            return sorted(matches, key=lambda m: (-m[0], -m[4].timestamp(), str(m[2])))[:10]
        words = literals(query) + self.terms
        if not words or (not self.terms and re.fullmatch(r"\S+\.[a-z0-9]{1,10}", query)):
            return []
        checks = [token, *patterns(self.terms)] if token and not self.hint else list(patterns(words))
        targets = [e for e in self.readable if e.path.suffix.casefold() in TEXT | DOCUMENTS]
        if not token and len(targets) >= 32:
            paths = [e.path for e in targets if e.path.suffix.casefold() in TEXT and e.version[3] <= 524288]
            hits = search_tools.rg_files(paths[:512], words) if paths else None
            if hits is not None:
                targets.sort(key=lambda e: e.path not in hits)
        nearby = []
        for e in targets:
            body = self.read(e).casefold()
            if all(pattern.search(body) for pattern in checks):
                matches.append(e.result(2))
                if len(matches) >= 10:
                    break
            elif len(words) == 1 and re.fullmatch("[a-z]{6,30}", query) and len(nearby) < 3:
                tokens = set(re.findall("[a-z]{5,31}", body[:32768]))
                if get_close_matches(query, tokens, n=1, cutoff=0.9):
                    nearby.append(e.result(0))
            if not self.remaining:
                self.scan["incomplete"] = True
                break
        return matches or nearby
