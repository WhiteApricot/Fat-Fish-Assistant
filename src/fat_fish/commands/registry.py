"""Built-in and extension dispatch for platform-neutral management commands."""
import asyncio
from dataclasses import dataclass
from typing import Callable

from fat_fish.persona.persona_settings import PERSONA_ROUTES
from fat_fish.work.effects import DANMAKU_ARGUMENT_LIMIT, DANMAKU_JSON_LIMIT


ALIASES = {"remind": "reminder", "comfirm": "confirm", "webresearch": "websearch"}
GROUP_MODES = {"mention": "mention", "@": "mention", "@触发": "mention",
               "smart": "smart", "智能": "smart", "智能插话": "smart"}


def platform_name(value):
    """Translate public command arguments to the stored platform identifiers."""
    value = value.lower()
    if value == "bilibili":
        raise ValueError("Unsupported platform")
    return {"bili": "bilibili", "飞书": "lark"}.get(value, value)


# Allowed argument counts include the subcommand itself.
ROUTES = {
    "xhs": {"": {0}, "help": {1, 2}, "status": {1}, "account": {1, 2}, "runtime": {1, 2},
            "task": {1, 2, 3},
            **dict.fromkeys(("enable", "disable", "capabilities", "feed", "confirm", "cancel"), {1}),
            **dict.fromkeys(("read", "deep", "image", "next", "search", "author", "comments", "shared",
                             "publish", "interact", "comment", "outsource", "block", "like", "favorite",
                             "explore", "interest", "recommend", "share", "daily-recommendation", "policy",
                             "bind", "chat", "group"),
                            set(range(1, 13)))},
    'mode': {'': {0}, 'help': {1}, 'daily': {1}, 'developer': {1}},
    'help': {'': {0}, 'bili': {1, 2}, 'xhs': {1, 2}, 'work': {1, 2, 3, 4}, '*': {1}},
    'role': {'': {0}, 'help': {1}, 'list': {1, 2}, 'add': {2, 3}, 'remove': {2, 3},
             'set': {3, 4}, 'grant': {5}, 'moderator-add': {2}, 'moderator-remove': {2}, 'global': {2, 3}, 'undo': {1}},
    'globaladmin': {'list': {1}, 'add': {2}, 'remove': {2}},
    'history': {'': {0}, 'all': {1}},
    'confirm': {'': {0}},
    'cancel': {'': {0}},
    'undo': {'': {0}, '*': {1}},
    'new': {'': {0}},
    'bili': {'': {0}, 'interest': set(range(2, 83)), 'access': {2, 3}, 'interact': {1, 2}, 'policy': {1, 2, 5, 6, 7, 8}, 'publish': set(range(1, 1504)), 'comment': set(range(2, 1006)), 'share': {2, 3, 4}, 'read': {2}, 'explore': {1, 2, 3}, 'recommend': {1, 2, 6}, 'schedule': {1, 2, 6, 7, 8}, 'search': set(range(2, 122)), 'results': {1, 2}, 'related': {2}, 'creator': {2}, 'comments': {3, 4}, 'thread': {4}, 'subtitles': {4}, 'status': {1, 2}, 'cancel': {2}},
    'naturalcommand': {'': {0}, 'on': {1}, 'off': {1}, 'global': {1, 2}},
    'websearch': {'': {0}, 'on': {1}, 'off': {1}, 'global': {1, 2}, 'sources': {1, 2}},
    'memory': {'': {0}, 'help': {1}, 'reset': {1}, 'remember': {2}, 'search': {2}, 'update': {3}, 'delete': {2},
               'status': {1}, 'on': {1}, 'off': {1}},
    'groupmemory': {'': {0}, 'help': {1}, 'reset': {1}, 'remember': {2}, 'search': {2}, 'update': {3}, 'delete': {2},
                    'status': {1}, 'on': {1}, 'off': {1}},
    'reminder': {'': {0}, 'help': {1}, 'add': {3}, 'addto': {4}, 'add-exact': {4}, 'addto-exact': {5},
                 'list': {1}, 'show': {2},
                 'delete': {2}, 'pause': {2}, 'resume': {2}, 'time': {3}, 'text': {3},
                 'select': {2, 3}, 'audio': {1}},
    'groupmode': {'': {0}, 'help': {1}, **dict.fromkeys(GROUP_MODES, {1})},
    'groupsettings': {'': {0}, 'help': {1}, 'cooldown': {2}},
    'whitelist': {'': {0}, 'help': {1}, 'add': {2}, 'remove': {2}, 'list': {1}, 'trust': {2, 3}},
    'blacklist': {'': {0}, 'help': {1}, 'add': {2}, 'remove': {2}, 'list': {1}},
    'persona': PERSONA_ROUTES,
    'globalpersona': PERSONA_ROUTES,
    'privatepersona': PERSONA_ROUTES,
    'grouppersona': PERSONA_ROUTES,
    'personal': {'': {0}, 'help': {1}, '简短': {1}, '标准': {1}, '详细': {1}},
    'work': {'': {0}, 'help': {1}, 'status': {1}, 'screens': {1}, 'screenshot': set(range(1, 13)),
             'features': {1, 2, 3}, 'feature': {1, 2, 3},
             'list': {2, 3}, 'find': {3}, 'get': {3}, 'save': {2, 3}, 'overwrite': {2, 3}, 'run': {2, 3},
             'agent': {5}, 'effects': {2, 3}, 'effect': set(range(2, 13)), 'tasks': {1},
             'computer': {3}, 'edit': {3, 4, 5}, 'apply': {2}, 'show': {2}, 'cancel': {2}, 'fetch': {2}, 'answer': {3}},
}
ROUTES["bili"].update({
    "help": {1}, "login-status": {1}, "reply-policy": {1}, "policy": set(range(1, 11)), "recommend": set(range(1, 11)),
    "schedule": set(range(1, 12)), "daily-recommendation": set(range(1, 12)),
    "comments": {2, 3, 4}, "thread": {3, 4}, "subtitles": {2, 3, 4, 6},
})

ROUTES["work"].update({"agent": set(range(3, 15)), "edit": set(range(3, 15)),
                       "models": {1, 2}, "project": set(range(2, 25))})

LOOKUP_ACTIONS = {
    "xhs": {"", "status", "capabilities", "help"},
    "mode": {"", "help"},
    "help": {"", "*"}, "history": {"", "all"}, "reminder": {"", "list", "show", "audio"},
    "persona": {"", "list"}, "privatepersona": {"", "list"}, "grouppersona": {"", "list"}, "globalpersona": {"", "list"},
    "role": {"", "list"}, "globaladmin": {"list"}, "blacklist": {"", "list"}, "whitelist": {"", "list"},
    "memory": {"", "search", "status"}, "groupmemory": {"", "search", "status"},
    "personal": {""}, "groupmode": {""}, "groupsettings": {""},
    "naturalcommand": {""}, "websearch": {""},
    "work": {"", "tasks", "show"},
}


def is_lookup(command):
    if command.name not in ROUTES:
        return False
    if command.args == ("help",) or command.name == "help":
        return True
    if command.name == "bili":
        from fat_fish.commands.bili_queries import is_bili_lookup
        return is_bili_lookup(command.args)
    if command.name == "work" and command.args[:1] in {("features",), ("feature",)}:
        return len(command.args) <= 2 or command.args[-1] == "status"
    if command.name == "work" and command.args[:1] == ("effects",) and command.args[-1:] == ("status",):
        return True
    if command.name == "websearch" and command.args == ("sources",):
        return True
    if command.name == "whitelist" and command.args == ("trust", "list"):
        return True
    if command.name in {"naturalcommand", "websearch"} and command.args == ("global",):
        return True
    return (command.args[0] if command.args else "") in LOOKUP_ACTIONS.get(command.name, ())


@dataclass(frozen=True)
class Command:
    name: str
    args: tuple[str, ...]


@dataclass(frozen=True)
class CommandRegistration:
    routes: dict
    handle: Callable
    help: str = ""
    authorize: Callable | None = None


class CommandRegistry:
    def __init__(self, builtins=None):
        self.registrations = {}
        if builtins is not None and builtins.keys() != ROUTES.keys():
            raise ValueError("Built-in command dispatch differs from the intent routes")
        for name, handler in (builtins or {}).items():
            self.registrations[name] = CommandRegistration(ROUTES[name], handler)

    def register(self, name, *, routes, help, authorize, handle):
        if (not name.isascii() or not name.isalnum() or name != name.lower()
                or name == "chat" or name in ALIASES or name in self.routes()):
            raise ValueError("Invalid or duplicate command name")
        self.registrations[name] = CommandRegistration(routes, handle, help, authorize)

    def routes(self):
        return {**ROUTES, **{name: entry.routes for name, entry in self.registrations.items()}}

    def help(self, admission):
        return {name: entry.help for name, entry in self.registrations.items()
                if entry.authorize is not None and entry.authorize(admission)}

    def find(self, name):
        return self.registrations.get(ALIASES.get(name, name))

    def proposal(self, name, args):
        if not isinstance(name, str) or name not in self.registrations or not isinstance(args, list):
            return None
        danmaku = name == "work" and args[:2] == ["effect", "danmaku"]
        structured = danmaku and len(args) == 3 and isinstance(args[2], str) and args[2].lstrip().startswith("{")
        max_args = DANMAKU_ARGUMENT_LIMIT if danmaku else 24 if name == "work" and args[:1] == ["project"] else 12
        if len(args) > max_args or any(
            not isinstance(arg, str) or not arg.strip() or any(ch in arg for ch in "\r\n\x00")
            or len(arg) > (DANMAKU_JSON_LIMIT if structured and index == 2 else 2000)
            for index, arg in enumerate(args)
        ):
            return None
        routes = self.registrations[name].routes
        if not danmaku and len(args) not in routes.get(args[0] if args else "", routes.get("*", ())):
            return None
        return Command(name, tuple(arg.strip() for arg in args))

    async def dispatch(self, command, admission, allowed, *, builtin_args):
        entry = self.find(command.name)
        if entry is None:
            return None
        if admission is None or not await asyncio.to_thread(allowed):
            return "当前会话权限不足。"
        if entry.authorize is None:
            # Built-in handlers preserve the legacy slash syntax and validate each mutation.
            return await entry.handle(*builtin_args)
        if not entry.authorize(admission):
            return "当前会话权限不足。"
        selector = command.args[0] if command.args else ""
        if len(command.args) not in entry.routes.get(selector, entry.routes.get("*", ())):
            return entry.help
        return await entry.handle(command, admission, allowed)
