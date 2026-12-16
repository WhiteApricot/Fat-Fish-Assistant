"""Local presentation labels. Approval and installation always use the original identifiers."""
import hashlib
import re

from fat_fish_management.plugin_inventory import identifier


_PREFIX = re.compile(r"^astrbot[-_]plugin(?:[-_]+|$)", re.I)


def _label(value):
    if not isinstance(value, str) or not value.isprintable() or len(value) > 100:
        return ""
    value = value.strip()
    return "" if re.fullmatch(r"[0-9a-fA-F]{64}", value) else value


def _metadata(instance, records, plugin, digest):
    import yaml

    identifier(plugin)
    if not re.fullmatch("[a-f0-9]{64}", digest):
        return {}
    record = records.get(plugin, {})
    installed = record.get("sha256") == digest
    parts = ("data", "plugins", plugin) if installed else ("private", "market-staged", digest, "package")
    folder = instance
    for part in parts:
        folder = folder / part
        if folder.is_symlink() or folder.is_junction() or not folder.is_dir():
            return {}
    for filename in ("metadata.yaml", "metadata.yml"):
        file = folder / filename
        if file.is_symlink() or file.is_junction() or not file.is_file() or file.stat().st_nlink != 1:
            continue
        with file.open("rb") as stream:
            content = stream.read(65537)
        if len(content) > 65536:
            return {}
        if installed and hashlib.sha256(content).hexdigest() != record.get("files", {}).get(filename):
            return {}
        try:
            meta = yaml.safe_load(content.decode("utf-8-sig"))
        except yaml.YAMLError:
            return {}
        if isinstance(meta, dict) and meta.get("name") == plugin:
            return meta
    return {}


def enrich_labels(instance, records, result):
    """Keep broken or incomplete metadata from hiding other review entries."""
    for item in result:
        plugin = item["plugin"]
        try:
            meta = _metadata(instance, records, plugin, item["sha256"])
        except (ImportError, ValueError, TypeError, OSError, RecursionError, OverflowError):
            meta = {}
        title = _label(meta.get("display_name"))
        if not title or _PREFIX.match(title):
            short = _PREFIX.sub("", plugin)
            title = " ".join(part.capitalize() if part.islower() else part
                             for part in re.split("[-_]+", short) if part)
        item.update(display_name=_label(title) or "未命名插件", author=_label(meta.get("author")))
