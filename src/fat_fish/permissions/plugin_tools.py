"""Version-bound market tool opt-ins shared by desktop controls and the gateway."""
from collections import Counter
import hashlib
import json
import re


def tool_scope(record, digest, catalog=None):
    """A bare digest is the original owner-only format. Fail closed on unknown records."""
    if not isinstance(digest, str) or len(digest) != 64:
        return "off"
    if catalog is None and record == digest:
        return "owner"
    for scope in ("owner", "global"):
        expected = {"scope": scope, "sha256": digest}
        if catalog is not None:
            expected["catalog"] = catalog
        if record == expected:
            return scope
    return "off"


def runtime_tools(manager, registry):
    """Accept unique, foreground tools with both registration and code in the same market plugin."""
    tools = tuple(t for t in manager.func_list if isinstance(getattr(t, "name", None), str))
    counts = Counter(t.name for t in tools)
    found = {}
    for tool in tools:
        name = tool.name
        module = getattr(tool, "handler_module_path", "")
        plugin = registry.get(module) if isinstance(module, str) else None
        if not getattr(plugin, "activated", False) or not getattr(plugin, "name", None):
            continue
        prefix = f"data.plugins.{plugin.name}."
        if (not module.startswith(prefix) or counts[name] != 1 or name.startswith("ffa_")
                or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name)
                or getattr(tool, "is_background_task", True)):
            continue
        source = getattr(tool, "handler", None)
        if source is None:
            source = getattr(type(tool), "call", None)
        if (getattr(source, "__module__", "") or "").startswith(prefix):
            found.setdefault(plugin.name, []).append(name)
    return {name: sorted(values) for name, values in found.items()}


def read_catalog(private):
    try:
        data = json.loads((private / "plugin-runtime-tools.json").read_bytes())
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError("工具清单格式错误")
    for item in data.values():
        if (not isinstance(item, dict) or not isinstance(item.get("sha256"), str)
                or not isinstance(item.get("tools"), list)
                or not all(isinstance(tool, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", tool)
                           for tool in item["tools"])):
            raise ValueError("工具清单格式错误")
    return data


def tool_list(name, row, runtime):
    """Use a separate consent key whenever the plugin advertises extra tools at runtime."""
    declared = row.get("tools", [])
    current = runtime.get(name)
    if not current or current.get("sha256") != row["sha256"]:
        return declared, None
    tools = current["tools"]
    payload = json.dumps([name, row["sha256"], tools], separators=(",", ":")).encode()
    return tools, hashlib.sha256(payload).hexdigest()
