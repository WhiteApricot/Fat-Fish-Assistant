"""Event views used by the chat and desktop command entry points."""

from dataclasses import dataclass


@dataclass
class DesktopSettingEvent:
    applied: bool = False
    code: str = "rejected"


def settings_reply(event, message, *, applied=False, code="rejected"):
    if isinstance(event, DesktopSettingEvent):
        event.applied, event.code = applied, "applied" if applied else code
    return message


class _ManagementEvent:
    """Expose a command view to existing handlers during a natural-language turn."""
    def __init__(self, event, message):
        self._event = event
        self.message_str = self.original_text = message.text
        self._extras = {"_ffa_message_event": message, "_ffa_natural": True}
        self.replies = []

    def __getattr__(self, name):
        return getattr(self._event, name)

    def set_extra(self, key, value):
        self._extras[key] = value

    def get_extra(self, key, default=None):
        if key in self._extras:
            return self._extras[key]
        return self._event.get_extra(key, default)

    def stop_event(self):
        pass

    async def send(self, result):
        text = result.get_plain_text() if hasattr(result, "get_plain_text") else result
        self.replies.append(text.removeprefix("【系统】"))
