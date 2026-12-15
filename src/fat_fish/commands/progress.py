"""Shared waiting notices for delayed operations."""
from .usage_mode import system_text


def waiting_messages(developer: bool, system: str, persona: str) -> tuple[str, ...]:
    voice = persona.strip().removeprefix("【系统】").strip() or "我还在处理，稍等一下。"
    return (system_text(system), voice) if developer else (voice,)
