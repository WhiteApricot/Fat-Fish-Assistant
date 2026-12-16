"""Authorize AstrBot plugin tools without granting the rest of the host catalog."""

import asyncio
from dataclasses import dataclass, field
from functools import partial
from types import SimpleNamespace

from fat_fish.commands.agent_tool import bind_native_tool, external_material
from fat_fish.permissions.native_plugins import as_handler, is_current
from fat_fish.permissions.plugin_tools import runtime_tools


@dataclass
class _ToolTurn:
    request: object
    authorize: object
    origin: str
    bindings: dict = field(default_factory=dict)
    plugins: dict = field(default_factory=dict)


def synthetic(event):
    return (event.get_extra("_ffa_platform_admission") is None
            and getattr(event, "get_platform_name", lambda: None)() in {"aiocqhttp", "lark"})


def eligible_turn(event):
    management = event.get_extra("_ffa_management_turn")
    return not (external_material(event) or event.get_extra("_ffa_search_blocked")
                or event.get_extra("_ffa_web_material") or event.get_extra("_ffa_search_result_seen")
                or management and management.explicit_reminder)


def _listed(grants, plugin, name, manager, registry):
    row = grants.get(plugin, {})
    tools = row.get("tools")
    if not isinstance(tools, list) or name not in tools:
        return False
    if row.get("runtime_catalog"):
        return runtime_tools(manager, registry).get(plugin) == tools
    return True


def _current(event, authorize, origin, grants, manager, raw, handler, plugin, registry):
    selected = getattr(event, "plugins_name", None)
    return (is_current(event) and event.get_extra("_ffa_platform_authorize") is authorize
            and event.unified_msg_origin == origin
            and event.get_extra("_ffa_native_grants") is grants
            and eligible_turn(event)
            and registry.get(raw.handler_module_path) is plugin and plugin.activated
            and (selected is None or plugin.name in selected)
            and manager.get_func(raw.name) is raw and raw.active and raw.handler is handler
            and _listed(grants(), plugin.name, raw.name, manager, registry))


async def begin_request(context, event, request):
    """Capture only tools the host offered and the current grant explicitly names."""
    from astrbot.core.agent.tool import ToolSet
    from astrbot.core.star.star_handler import star_map

    offered, request.func_tool = request.func_tool, None
    event.set_extra("_ffa_native_tools", {})
    authorize = event.get_extra("_ffa_platform_authorize")
    event._ffa_tool_turn = _ToolTurn(request, authorize, event.unified_msg_origin)
    grants = event.get_extra("_ffa_native_grants")
    if grants and not is_current(event):
        raise asyncio.CancelledError("Unbound plugin event")
    if not offered or not grants or not eligible_turn(event):
        return
    access = await asyncio.to_thread(grants)
    if not any(row.get("tools") for row in access.values()):
        return
    manager = context.get_llm_tool_manager()
    # Use the host's permission-guarded wrappers even for personas offering raw tools.
    guarded = manager.get_full_tool_set()
    for candidate in offered.tools:
        name = candidate.name
        raw = manager.get_func(name)
        if (not raw or not raw.active or name.startswith("ffa_") or raw.is_background_task
                or getattr(candidate, "_wrapped", candidate) is not raw):
            continue
        plugin = star_map.get(raw.handler_module_path)
        if not plugin or not plugin.activated or not _listed(access, plugin.name, name, manager, star_map):
            continue
        tool = guarded.get_tool(name)
        if getattr(tool, "_wrapped", None) is not raw:
            continue
        # Ask the pinned manager before exposing the schema. Its wrapper checks
        # again at invocation, including dashboard changes between the two.
        with as_handler(event, plugin.name):
            run = SimpleNamespace(context=SimpleNamespace(event=event))
            if await manager._check_tool_permission(name, run) is not None:
                continue
        check = partial(_current, event, authorize, event.unified_msg_origin, grants,
                        manager, raw, raw.handler, plugin, star_map)
        if request.func_tool is None:
            request.func_tool = ToolSet()
        bind_native_tool(event, request, tool, check)
        event._ffa_tool_turn.plugins[name] = plugin.name


async def finalize_request(event, request):
    """After every plugin hook, rebuild from trusted bindings, never the merged catalog."""
    if event.get_extra("_ffa_platform_admission") is None:
        if synthetic(event):
            request.func_tool = None
        return
    offered, request.func_tool = request.func_tool, None
    turn = getattr(event, "_ffa_tool_turn", None)
    if (not turn or turn.request is not request or not turn.authorize
            or (event.get_extra("_ffa_native_grants") and not is_current(event))
            or event.get_extra("_ffa_platform_authorize") is not turn.authorize
            or event.unified_msg_origin != turn.origin or event.get_extra("_ffa_reply_superseded")
            or not await asyncio.to_thread(turn.authorize)):
        raise asyncio.CancelledError("Expired model request")
    visible = {}
    if offered:
        from astrbot.core.agent.tool import ToolSet

        clean = ToolSet()
        for name, (tool, allowed) in tuple(turn.bindings.items()):
            candidate = offered.get_tool(name)
            # get_full_tool_set() constructs fresh wrappers for every plugin merge.
            if candidate is not tool and (not hasattr(tool, "_wrapped")
                                          or getattr(candidate, "_wrapped", None) is not tool._wrapped):
                continue
            if await asyncio.to_thread(allowed):
                clean.add_tool(tool)
                visible[name] = (tool, allowed)
        if visible:
            request.func_tool = clean
    event.set_extra("_ffa_native_tools", visible)
    turn.bindings = visible.copy()
