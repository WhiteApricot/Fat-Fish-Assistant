"""Instance presentation preferences. Never save defaults over explicit feature choices."""
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

MODES = {"developer": "开发者", "daily": "日常"}


def read_mode(private):
    try:
        value = json.loads((Path(private) / "usage-mode.json").read_text(encoding="utf-8"))
        if isinstance(value, dict) and value.get("mode") in MODES:
            return value["mode"]
    except (OSError, ValueError, TypeError, RecursionError):
        pass
    return "developer"


def set_mode(private, value):
    if value not in MODES:
        raise ValueError("Unknown usage mode")
    destination = Path(private) / "usage-mode.json"
    with NamedTemporaryFile("w", dir=private, delete=False, encoding="utf-8") as stream:
        json.dump({"mode": value}, stream)
    try:
        os.replace(stream.name, destination)
    finally:
        Path(stream.name).unlink(missing_ok=True)


class SystemText(str):
    """Tag program output without changing the original string for history and quotes."""


def system_text(text):
    return SystemText("【系统】" + text.removeprefix("【系统】"))


def render(text, mode):
    if isinstance(text, SystemText) and mode == "daily":
        return text.removeprefix("【系统】")
    return text
