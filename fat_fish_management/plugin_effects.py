"""Classify platform effects independently of plugin names or command spelling."""

import ast

# Native capabilities are notices. Only interference with shared host state needs consent.
NOTICE = {
    "method_eval": "插件调用了对象的 eval 方法，可能是图像或模型计算，不能仅凭名称判断在执行代码。",
    "image_lookup": "可以从聊天平台取回图片，可能读取本机的图片缓存。",
    "platform_send": "插件有自己的发送通道，可能跳过肥鱼助手的消息处理和收件人检查。",
    "moderate_group": "插件可以禁言群成员或全群，可能影响其他人发言。",
    "remove_member": "插件可以将成员移出群聊。",
    "manage_group": "插件可以更改群设置、管理员或成员资料。",
    "remove_files": "插件可以删除群文件或文件夹，删除后可能无法恢复。",
    "manage_contacts": "插件可以处理好友或入群请求、删除好友或退出群聊。",
    "recall_message": "插件可以撤回消息，可能影响其他人看到的内容。",
    "change_model": "插件可以切换模型，可能影响共享该模型的其他会话和费用。",
    "remove_history": "插件可以删除会话记录，可能无法恢复。",

    "unknown_platform": "无法确认插件会调用哪些聊天平台操作，可能直接发消息或更改账号设置。",
    "host_execution": "插件可以在电脑上执行程序或动态代码，可能读取或更改本机文件。",
}
ADVISORY = {
    "reply_filter": "插件会在部分情况下清空或替换待发回复。请检查普通回答和系统回执有没有漏发或重复。",
    "request_filter": "插件会在部分请求中替换工具、提示词或上下文。请检查原有人格、指令和连续对话。",
    "method_wrapper": "插件会替换现有对象的方法。如果这个对象由其他功能共用，调用方式也可能改变。",
}
# Capability names alone never establish a verified failure.
HIGH_RISK = {
    "verified_chat_loss": "同一条模拟私聊原本会触发一次默认回答。复现插件的接管操作后，默认回答不再触发，聊天将由插件自己处理。"
                          "仅改指令名或保存位置无法保留原聊天流程，强行恢复还可能重复回答。",
}
OVERRIDE = {
    **HIGH_RISK,
    "chat_override": "插件可能接管聊天，尚未证实肥鱼助手原有的回答会失效。",
    "process_control": "插件含结束系统进程的操作，可能关闭正在使用的程序，未保存的内容可能丢失。",
    "dashboard_write": "插件可能修改肥鱼助手的设置页面，导致页面打不开，或下次启动时文件校验失败。",
    "platform_control": "插件可能启动或改变聊天连接，尚未证实会影响已有连接。",
    "stop_all": "插件会直接停止整类消息的后续处理，肥鱼助手可能收不到提问或指令。",
    "clear_tools": "插件会清空模型可用的工具，原有的自然语言指令和其他插件工具可能失效。",
    "clear_context": "插件会清空对话历史，追问时肥鱼助手可能不记得上文。",
    "clear_prompt": "插件会清空系统提示，原有人格或已注入的记忆可能失效。",
    "clear_reply": "插件会清空回复，可能导致用户收不到回答或任务回执。",
    "host_loop": "插件可能改变后台任务的运行方式，导致其他插件或核心停止响应。",
    "platform_hook": "插件会更换聊天平台的消息处理方法，可能同时影响其他插件收发消息。",
    "registry_change": "插件可能改写共享的插件或模块登记信息，导致其他功能失效。",
}
MESSAGES = {**NOTICE, **ADVISORY, **OVERRIDE}
ACTIONS = {
    "get_image": "image_lookup",
    "set_group_ban": "moderate_group", "set_group_whole_ban": "moderate_group",
    "set_group_kick": "remove_member", "set_group_admin": "manage_group",
    "set_group_name": "manage_group", "set_group_special_title": "manage_group",
    "delete_group_file": "remove_files", "delete_group_folder": "remove_files",
    "delete_friend": "manage_contacts", "set_group_leave": "manage_contacts",
    "set_friend_add_request": "manage_contacts", "set_group_add_request": "manage_contacts",
    "delete_msg": "recall_message", "set_model": "change_model",
    "delete_conversation": "remove_history", "delete_thread": "remove_history",
}
SEND = {"send_group_msg", "send_private_msg", "send_group_forward_msg", "send_private_forward_msg", "send_msg"}


def effects(proposal):
    return {r["capability"] for r in proposal.get("review", ())} & MESSAGES.keys()


def verified_conflicts(proposal):
    """Only normalized findings from the current package replay can justify L4."""
    return {r["capability"] for r in proposal.get("review", ())
            if r["capability"] in HIGH_RISK and r.get("file") == "main.py"
            and r.get("probe") == "default_chat" and r.get("evidence") == {
                "version": 1, "before": 1, "after": 0, "incompatible": "global_suppression"}}


def _name(expr):
    return getattr(expr, "attr", getattr(expr, "id", ""))


def _empty(expr):
    return ((isinstance(expr, ast.Constant) and expr.value in (None, ""))
            or (isinstance(expr, (ast.Tuple, ast.List)) and not expr.elts)
            or (isinstance(expr, ast.Dict) and not expr.keys))


def conditional_writes(tree):
    """Offer targeted review for conditional suppression or a shared method wrapper."""
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.AsyncFunctionDef, ast.FunctionDef)):
            continue
        hooks = {_name(d.func if isinstance(d, ast.Call) else d) for d in fn.decorator_list}
        routed = hooks & {"on_decorating_result", "on_llm_response", "on_llm_request"}
        wrappers = {n.name for n in fn.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and any(isinstance(d, ast.Call) and _name(d.func) == "wraps" for d in n.decorator_list)}
        if not wrappers and not routed:
            continue
        nodes = list(ast.walk(fn))
        if wrappers:
            for n in nodes:
                if (isinstance(n, ast.Call) and _name(n.func) == "setattr" and len(n.args) == 3
                        and isinstance(n.args[2], ast.Name) and n.args[2].id in wrappers):
                    yield n.lineno, "method_wrapper"
        if not routed:
            continue
        params = {a.arg for a in fn.args.args + fn.args.posonlyargs} - {"self", "cls"}
        results = {n.targets[0].id for n in nodes if isinstance(n, ast.Assign)
                   and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)
                   and isinstance(n.value, ast.Call) and isinstance(n.value.func, ast.Attribute)
                   and n.value.func.attr == "get_result" and _name(n.value.func.value) in params}
        for n in nodes:
            if isinstance(n, ast.Assign) and _empty(n.value):
                targets = n.targets
            elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "clear":
                targets = [n.func.value]
            else:
                continue
            for target in targets:
                if not isinstance(target, ast.Attribute):
                    continue
                owner = _name(target.value)
                if "on_decorating_result" in hooks and target.attr == "chain" and owner in results:
                    yield n.lineno, "reply_filter"
                elif "on_llm_response" in hooks and target.attr == "completion_text" and owner in params:
                    yield n.lineno, "reply_filter"
                elif "on_llm_request" in hooks and owner in params and target.attr in {
                        "func_tool", "tools", "contexts", "system_prompt"}:
                    yield n.lineno, "request_filter"


def host_writes(tree):
    """Find direct, unconditional writes to AstrBot hook inputs. Skip gated or unrelated code."""
    request = {"func_tool": "clear_tools", "tools": "clear_tools", "contexts": "clear_context",
               "system_prompt": "clear_prompt"}
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.AsyncFunctionDef, ast.FunctionDef)):
            continue
        decorators = [d.func if isinstance(d, ast.Call) else d for d in fn.decorator_list]
        hooks = {_name(d) for d in decorators}
        if hooks & {"command", "command_group", "regex", "llm_tool", "permission_type", "custom_filter"}:
            continue
        if not hooks & {"event_message_type", "on_llm_request", "on_decorating_result", "on_llm_response"}:
            continue
        args = [a.arg for a in fn.args.posonlyargs + fn.args.args]
        if args and args[0] in {"self", "cls"}:
            args.pop(0)
        if not args:
            continue
        event = args[0]
        fields = request if "on_llm_request" in hooks else {"completion_text": "clear_reply"} if "on_llm_response" in hooks else {}
        for stmt in fn.body:
            if isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.TryStar,
                                 ast.Match, ast.Return, ast.Raise, ast.With, ast.AsyncWith)):
                break
            expr = getattr(stmt, "value", None)
            if isinstance(expr, ast.Await):
                expr = expr.value
            if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute):
                owner = expr.func.value
                if isinstance(owner, ast.Name) and owner.id == event:
                    if expr.func.attr == "stop_event" and "event_message_type" in hooks:
                        yield stmt.lineno, "stop_all"
                    elif (expr.func.attr == "set_result" and len(expr.args) == 1
                          and _empty(expr.args[0]) and "on_decorating_result" in hooks):
                        yield stmt.lineno, "clear_reply"
                if expr.func.attr == "clear" and isinstance(owner, ast.Attribute):
                    if (len(args) > 1 and isinstance(owner.value, ast.Name) and owner.value.id == args[1]
                            and owner.attr in fields):
                        yield stmt.lineno, fields[owner.attr]
                    if ("on_decorating_result" in hooks and owner.attr == "chain"
                            and isinstance(owner.value, ast.Call) and isinstance(owner.value.func, ast.Attribute)
                            and owner.value.func.attr == "get_result"
                            and isinstance(owner.value.func.value, ast.Name) and owner.value.func.value.id == event):
                        yield stmt.lineno, "clear_reply"
            if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
                targets = stmt.targets if isinstance(stmt, ast.Assign) else (stmt.target,)
                for target in targets:
                    if isinstance(target, ast.Name) and target.id in args:
                        break
                    if (len(args) > 1 and isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name)
                            and target.value.id == args[1] and target.attr in fields and _empty(expr)):
                        yield stmt.lineno, fields[target.attr]
                else:
                    continue
                break
