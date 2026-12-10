"""Desktop startup selections for the managed single-process instance."""
import json
import os
import tempfile


NATIVE = {"qq": "aiocqhttp", "lark": "lark"}
PLATFORMS = ("qq", "lark", "bilibili")
BILI_DISABLED = "FFA_BILI_RUNTIME_DISABLED"


def _runtime_settings(instance):
    path = instance / "private/ffa-bilibili-runtime.json"
    if not path.is_file():
        return {}
    values = json.loads(path.read_text(encoding="utf-8-sig"))
    if (not isinstance(values, dict) or len(values) > 64 or any(
        not (key in {"FASTEMBED_CACHE_PATH", "HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE"}
             or key.startswith(("FFA_BILI_", "FFA_DSH_BILI_")) and
             not any(word in key for word in ("TOKEN", "PASSWORD", "COOKIE", "SECRET", "_KEY")))
        or not isinstance(value, str) or not value or len(value) > 1000 or "\x00" in value
        for key, value in values.items()
    )):
        raise ValueError("Invalid local Bilibili runtime settings")
    return values


def _apply_runtime_settings(values, environment):
    for key, value in values.items():
        environment.setdefault(key, value)
    if values.get(BILI_DISABLED) == "1" or environment.get(BILI_DISABLED) == "1":
        environment[BILI_DISABLED] = "1"
        for key in tuple(environment):
            if key.startswith("FFA_BILI_ENABLE_"):
                environment[key] = "0"


def runtime_environment(instance, environment):
    _apply_runtime_settings(_runtime_settings(instance), environment)


def startup_environment(instance, environment):
    values = _runtime_settings(instance)
    _apply_runtime_settings(values, environment)
    native = _native_settings(instance)
    environment["FFA_DESKTOP_PLATFORM_SELECTION"] = ",".join(
        _selection(instance, native, environment)["enabled"]
    )


def _native_settings(instance):
    return json.loads((instance / "data/cmd_config.json").read_text(encoding="utf-8-sig"))


def read_selection(instance, environ=None):
    native = _native_settings(instance)
    settings = _runtime_settings(instance)
    effective = dict(os.environ if environ is None else environ)
    _apply_runtime_settings(settings, effective)
    return native, settings, _selection(instance, native, effective)


def _selection(instance, native, environment):
    rows = native.get("platform", ())
    configured = [name for name, kind in NATIVE.items() if any(row.get("type") == kind for row in rows)]
    enabled = [name for name, kind in NATIVE.items() if any(
        row.get("type") == kind and row.get("enable") for row in rows)]
    if (environment.get("FFA_BILI_WHALE_CLI") or environment.get("FFA_DSH_READONLY_LAUNCHER")
            or (instance / "private/ffa-dsh-runtime.json").is_file()):
        configured.append("bilibili")
        if environment.get(BILI_DISABLED) != "1":
            enabled.append("bilibili")
    return {"configured": configured, "enabled": enabled}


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
