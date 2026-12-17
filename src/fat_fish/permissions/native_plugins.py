"""Scope native AstrBot handlers to an admitted FFA event.

The managed baseline already owns the Core and three bundled plugins. New plugins opt in per
account and conversation, independently of the host's own plugin_set.
"""
import asyncio
import json
import re
from contextlib import contextmanager
from contextvars import ContextVar

from fat_fish.permissions.plugin_tools import read_catalog, tool_list, tool_scope
from fat_fish.permissions.service import PermissionService


BASELINE = frozenset({
    "fat_fish_core",
    "astrbot_plugin_livingmemory", "astrbot_plugin_continuous_message", "meme_manager",
})
_current = ContextVar("ffa_native_origin", default=None)


@contextmanager
def origin(event, allowed):
    bound = [event, allowed]
    token = _current.set(bound)
    try:
        yield
    finally:
        bound.clear()
        _current.reset(token)


def is_current(event):
    bound = _current.get()
    return bool(bound and bound[0] is event and bound[1] is event.get_extra("_ffa_platform_authorize"))


def load_grants(path, room, owner_private=False, *, admission=None, command_text=""):
    if room.provider.platform not in {"qq", "lark"}:
        return {}
    try:
        inventory = json.loads(path.with_name("plugin-inventory.json").read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        inventory = {"schema": 1, "plugins": {}}
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(inventory, dict) or inventory.get("schema") != 1 or not isinstance(inventory.get("plugins"), dict):
        return {}
    market = inventory["plugins"]
    tool_grants = {}
    runtime = {}
    if market:
        try:
            data = json.loads(path.with_name("plugin-owner-tools.json").read_bytes())
            if isinstance(data, dict):
                runtime = read_catalog(path.parent)
                tool_grants = data
        except (OSError, ValueError, RecursionError):
            pass
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        data = {"plugins": {}}
    except (OSError, ValueError, RecursionError):
        return {}
    plugins = data.get("plugins") if isinstance(data, dict) else None
    if not isinstance(plugins, dict):
        return {}
    required = {"platform": room.provider.platform, "instance": room.provider.instance,
                "bot": room.bot, "kind": room.kind.value, "peer": room.peer, "thread": room.thread}
    result = {}
    # Only expose the native identity query on this exact command turn.
    if (admission is not None and command_text.strip() == "/sid"
            and "builtin_commands" not in plugins):
        result["builtin_commands"] = {**required, "commands": ["sid"]}
    for name, receipt in market.items():
        digest = receipt.get("sha256") if isinstance(receipt, dict) else None
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            return {}
        if name not in plugins and name not in BASELINE and name and name != "*":
            result[name] = {**required, "commands": True, "plugin_sha256": digest}
            # The role describes this authenticated sender, never the plugin itself.
            # Explicit per-room records below keep their original restrictions.
            if admission is not None and PermissionService.is_global_admin(admission):
                result[name]["admin"] = True
            tools, catalog = tool_list(name, receipt, runtime)
            scope = tool_scope(tool_grants.get(name), digest, catalog)
            allowed = scope == "global" or (scope == "owner" and owner_private and room.kind.value == "private")
            if allowed and isinstance(tools, list):
                result[name]["tools"] = tools
                if catalog:
                    result[name]["runtime_catalog"] = catalog
    for name, rows in plugins.items():
        if not name or name == "*" or not isinstance(rows, list):
            continue
        applicable = [row for row in rows if isinstance(row, dict)
                      and all(row.get(k) == v for k, v in required.items())]
        if len(applicable) != 1:
            continue
        row = applicable[0]
        if name in market:
            if row.get("plugin_sha256") != market[name]["sha256"]:
                continue
        elif "plugin_sha256" in row:
            continue
        result[name] = row
    # The grant file cannot itself authorize handler suppression. Only a
    # separately verified decision for this installed package can do that.
    for name, grant in result.items():
        grant.pop("adapter", None)
        grant.pop("link_dialog", None)
        receipt = market.get(name)
        if receipt and receipt.get("name") == name:
            from fat_fish_management.plugin_feedback import active_adapter
            try:
                approved = active_adapter(path.parent.parent, receipt)
                if approved:
                    grant["adapter"] = approved
            except (OSError, TypeError, ValueError, LookupError, RecursionError):
                pass  # An unreadable optional plan must not disable the native handler.
        if not receipt or "intercept" not in (receipt.get("features") or ()):
            continue
        if command_text and not _link_with_body(command_text):
            continue
        from fat_fish_management.plugin_dialog import active_handlers
        handlers = active_handlers(path.parent.parent, receipt)
        if handlers:
            grant["link_dialog"] = handlers
    return result


def grants(event):
    read = event.get_extra("_ffa_native_grants")
    return read() if callable(read) else {}


async def active_plugins(context, event, configured):
    """Reject stale rows before they can displace normal FFA participation."""
    if not configured:
        return set()
    from astrbot.core.star.session_plugin_manager import SessionPluginManager

    umo = event.unified_msg_origin
    enabled = context.get_config(umo=umo).get("plugin_set", ["*"])
    selected = set()
    for name in configured:
        plugin = context.get_registered_star(name)
        if (plugin and plugin.activated and (enabled == ["*"] or name in enabled)
                and await SessionPluginManager.is_plugin_enabled_for_session(umo, name)):
            selected.add(name)
    # Never hand one ambient message to two competing participation policies.
    participants = {name for name in selected if configured[name].get("participate") is True}
    if len(participants) > 1:
        selected.difference_update(participants)
    return selected


def visible_plugins(event, enabled):
    if event.get_extra("_ffa_platform_admission") is None:
        return enabled
    native = grants(event)
    if event.get_extra("_ffa_native_participation"):
        native = {name: row for name, row in native.items() if row.get("participate") is True}
    names = BASELINE | native.keys()
    if enabled is None:
        return sorted(names)
    allowed = set(enabled)
    if "fat_fish_guard" in allowed:
        allowed.add("fat_fish_core")
    return sorted(names.intersection(allowed))


def filter_matches(event, plugin, matcher, config):
    with as_handler(event, plugin):
        # Native session isolation does not confer FFA administrator rights.
        if (event.get_extra("_ffa_platform_admission") is not None
                and getattr(getattr(matcher, "permission_type", None), "name", None) == "SHARED_GROUP_ADMIN"
                and event.get_group_id() and not event.is_admin()):
            return False
        matched = matcher.filter(event, config)
        aliases = getattr(matcher, "_ffa_original_names", None)
        if matched and isinstance(aliases, dict) and event.get_extra("_ffa_reply_is_command"):
            # Remember only a name actually matched by the approved command
            # filter. Permission checks and argument binding still see the alias.
            handler = matcher.get_handler_md()
            text = event.message_str
            for alias in sorted(aliases, key=len, reverse=True):
                word = r"\s+".join(re.escape(part) for part in alias.split())
                match = re.match(r"\s*/?(" + word + r")(?=\s|$)", text)
                if match:
                    restored = text[:match.start(1)] + aliases[alias] + text[match.end(1):]
                    event.set_extra("_ffa_command_view", (plugin, handler.handler_name, text, restored))
                    break
        return matched


@contextmanager
def _command_view(event, plugin, handler, category):
    view = event.get_extra("_ffa_command_view") if category == "command" else None
    if not view or view[:3] != (plugin, handler, event.message_str):
        yield
        return
    try:
        event.message_str = view[3]
        yield
    finally:
        event.message_str = view[2]


_URL = re.compile(r"https?://[^\s<>【】《》，。！？、；]+", re.I)
_TITLE = re.compile(r"(?:【[^【】]+】|《[^《》]+》|\[[^\[\]]+\])")


def _link_with_body(text):
    """Use message structure only. Keep bare links and bracketed share titles."""
    if not text or "://" not in text or text.lstrip().startswith("/"):
        return False
    body, count = _URL.subn(" ", text)
    return count > 0 and any(c.isalnum() for c in _TITLE.sub(" ", body))


def _dialog_handlers(event):
    if event.get_extra("_ffa_reply_is_command") or event.get_extra("_ffa_material"):
        return {}
    message = event.get_extra("_ffa_message_event")
    if getattr(message, "media", ()) or not _link_with_body(getattr(message, "text", event.message_str)):
        return {}
    return {name: grant["link_dialog"] for name, grant in grants(event).items()
            if grant.get("link_dialog")}


def prefer_specific_commands(event, handlers, stars, command_type):
    """Within a plugin a multiword command takes precedence over its parent."""
    fallback = event.get_extra("_ffa_native_command_fallback")
    if event.get_extra("_ffa_platform_admission") is not None:
        if not fallback and (skip := _dialog_handlers(event)):
            # Filter by the registered handler before running any of its
            # matchers. A plugin can still serve other hooks and commands.
            handlers = [h for h in handlers
                        if h.handler_name not in skip.get(stars[h.handler_module_path].name, ())
                        or any(isinstance(f, command_type) or hasattr(f, "get_complete_command_names")
                               for f in h.event_filters)]
        # A renamed admin command must not inherit the identity query's exception.
        handlers = [h for h in handlers if stars[h.handler_module_path].name != "builtin_commands"
                    or (fallback and h.handler_module_path == "astrbot.builtin_stars.builtin_commands.main"
                        and h.handler_name == "sid" and event.message_str.strip().removeprefix("/") == "sid")]
    if not fallback:
        return handlers
    text = " ".join(event.message_str.strip().split())
    selected = []
    longest = {}
    for handler in handlers:
        name = stars[handler.handler_module_path].name
        width = max((len(alias) for matcher in handler.event_filters
                     if isinstance(matcher, command_type)
                     for alias in matcher.get_complete_command_names()
                     if text == alias or text.startswith(alias + " ")), default=0)
        longest[name] = max(longest.get(name, 0), width)
        selected.append((handler, name, width))
    return [h for h, name, width in selected if not width or width == longest[name]]


def reserved_command(event, name, command_filters):
    """Identify a raw slash command before invoking any handler or custom filter."""
    if not event.get_extra("_ffa_reply_is_command") or name not in grants(event):
        return False
    text = " ".join(event.message_str.strip().split())
    return any(text == alias or text.startswith(alias + " ")
               for matcher in command_filters for alias in matcher.get_complete_command_names())


def command_allowed(event, name):
    admission = event.get_extra("_ffa_platform_admission")
    if admission is None:
        return True
    if (event.get_extra("_ffa_reply_is_command") is not True
            or event.get_extra("_ffa_material") or event.get_extra("_ffa_original_input")):
        return False
    commands = grants(event).get(name, {}).get("commands")
    if commands is True:
        return PermissionService.is_global_admin(admission)
    # Only exact top-level commands may be exposed to members. Never include
    # an entire command group unless all subcommands are safe for this role.
    words = event.message_str.strip().removeprefix("/").split()
    return bool(words and isinstance(commands, list) and words[0] in commands)


@contextmanager
def as_handler(event, name):
    admission = event.get_extra("_ffa_platform_admission")
    if admission is None:
        yield
        return
    old = event.role
    try:
        grant = grants(event).get(name, {})
        event.role = ("admin" if grant.get("admin") is True
                      and PermissionService.is_global_admin(admission) else "member")
        yield
    finally:
        event.role = old


async def call_scoped(event, name, iterator, handler_name=None, category=None):
    # Yield back to the Agent with the original role. A downstream hook or
    # another listener must never inherit a command handler's admin status.
    scoped = name in (event.get_extra("_ffa_native_selected") or ())
    try:
        while True:
            plan = None
            if scoped:
                authorize = event.get_extra("_ffa_platform_authorize")
                current = grants(event).get(name) if authorize and await asyncio.to_thread(authorize) else None
                if current is None:
                    event.stop_event()
                    return
                candidate = current.get("adapter")
                if handler_name and isinstance(candidate, dict):
                    plan = next((item for item in candidate.get("adapters", [candidate])
                                 if item.get("handler") == handler_name), None)
            try:
                with (as_handler(event, name),
                      _command_view(event, name, handler_name, category if scoped else None)):
                    if plan:
                        from fat_fish.permissions.plugin_adapter import before_handler, after_handler
                        with before_handler(event, plan, category) as proceed:
                            if not proceed:
                                return
                            previous = event.get_result() if plan.get("phase") == "output" else None
                            result = await anext(iterator)
                        if plan.get("phase") == "output" and grants(event).get(name, {}).get("adapter") == candidate:
                            after_handler(event, plan, previous)
                    else:
                        result = await anext(iterator)
            except StopAsyncIteration:
                break
            if scoped and result is not None:
                from astrbot.core.provider.entities import ProviderRequest
                if isinstance(result, ProviderRequest):
                    event.call_llm = True
            yield result
    finally:
        await iterator.aclose()
