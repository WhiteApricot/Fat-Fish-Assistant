"""Desktop startup selections for the managed single-process instance."""
import json
import os
import tempfile


NATIVE = {"qq": "aiocqhttp", "lark": "lark"}
PLATFORMS = ("qq", "lark", "bilibili")
BILI_DISABLED = "FFA_BILI_RUNTIME_DISABLED"


def read_selection(instance):
    native = json.loads((instance / "data/cmd_config.json").read_text(encoding="utf-8-sig"))
    runtime_file = instance / "private/ffa-bilibili-runtime.json"
    environment = json.loads(runtime_file.read_text(encoding="utf-8")) if runtime_file.exists() else {}
    rows = native.get("platform", ())
    configured = [name for name, kind in NATIVE.items() if any(row.get("type") == kind for row in rows)]
    enabled = [name for name, kind in NATIVE.items() if any(
        row.get("type") == kind and row.get("enable") for row in rows)]
    if environment.get("FFA_BILI_WHALE_CLI") or (instance / "private/ffa-dsh-runtime.json").is_file():
        configured.append("bilibili")
        if environment.get(BILI_DISABLED) != "1":
            enabled.append("bilibili")
    return native, environment, {"configured": configured, "enabled": enabled}


def publish_json(path, record):
    handle = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".desktop-platform-", delete=False)
    pending = path.with_name(os.path.basename(handle.name))
    try:
        with handle:
            json.dump(record, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def save_selection(instance, native, environment, desired, configured):
    if len(desired) != len(set(desired)) or not set(desired) <= set(configured):
        raise ValueError("Invalid desktop platform selection")
    for row in native.get("platform", ()):
        for name, kind in NATIVE.items():
            if row.get("type") == kind:
                row["enable"] = name in desired
    if "bilibili" in configured:
        environment[BILI_DISABLED] = "0" if "bilibili" in desired else "1"
        publish_json(instance / "private/ffa-bilibili-runtime.json", environment)
    publish_json(instance / "data/cmd_config.json", native)
