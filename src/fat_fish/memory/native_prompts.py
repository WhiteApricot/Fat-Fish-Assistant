"""LivingMemory dashboard access to FFA's actual extraction instructions."""
from tempfile import NamedTemporaryFile
from pathlib import Path

from .experience import sensitive_information
from .living_memory_adapter import EXTRACTION_PROMPT


def current(file):
    if file is not None:
        try:
            value = file.read_text(encoding="utf-8").strip()
            if value and len(value) <= 2000 and not sensitive_information(value):
                return value
        except (OSError, UnicodeError):
            pass
    return EXTRACTION_PROMPT


def effective(file):
    value = current(file)
    if value == EXTRACTION_PROMPT:
        return value
    return "Administrator extraction preferences:\n" + value + "\nMandatory constraints take priority:\n" + EXTRACTION_PROMPT


def prompts(runtime, path, data):
    file = runtime.path.with_name("extraction-prompt.txt")
    value = current(file)
    entry = dict(id="extraction", name="长期记忆事实提取", category="memory_processing",
                 description="适用于所有会话的新提取任务。自定义时始终附加默认的证据、隐私和 JSON 约束。最多 2000 字。",
                 is_custom=value != EXTRACTION_PROMPT, variables=[])
    if path == "prompts":
        return dict(prompts=[entry], categories=[dict(id="memory_processing", name="记忆处理")])
    if data.get("id") != entry["id"]:
        raise ValueError
    if path in {"prompts/detail", "prompts/default"}:
        return dict(entry, content=EXTRACTION_PROMPT if path.endswith("/default") else value)
    if path not in {"prompts/reset", "prompts/update"}:
        raise NotImplementedError
    value = EXTRACTION_PROMPT if path.endswith("/reset") else data.get("content")
    if not isinstance(value, str) or not value.strip() or len(value) > 2000 or sensitive_information(value):
        raise ValueError
    stream = NamedTemporaryFile(mode="w", encoding="utf-8", dir=file.parent, delete=False)
    tmp = Path(stream.name)
    try:
        with stream:
            stream.write(value.strip())
        tmp.replace(file)
    finally:
        tmp.unlink(missing_ok=True)
    return dict(id="extraction", is_custom=value.strip() != EXTRACTION_PROMPT)
