"""Conservative feature evidence from package code, never imports the plugin.

Only fixed category IDs survive the scan. They are advisory, not grants.
"""
import ast
import hashlib
import json
import re
from pathlib import Path

# Each entry describes an observable interaction and a reversible next step.
NOTES = {
    "memory": "肥鱼助手已有 Living Memory。如果插件也独立保存记忆，可能重复记录或想起不同版本的事情。清除一边的记录后，另一边可能仍有副本。建议只开启一套自动记忆，删除时分别检查两边。",
    "archive": "插件可能另存聊天记录。清除肥鱼助手的记忆后，备份可能还在。请单独检查插件的保存范围和清理方式。",
    "external": "聊天内容可能发到外部服务。请先核对接收方和会话范围，不希望分享时停用此功能。",
    "profile": "插件可能独立维护用户画像。修改或删除肥鱼助手中的个人资料后，请同时检查插件里是否还留有旧信息。",
    "persona": "插件可能改动人格。和已有的人格设置一起使用时，语气可能反复变化。建议只让一处自动调整人格。",
    "context": "插件可能裁剪、撤销或重新整理对话。追问时可能漏掉前文，建议先用短对话检查能否接上话题。",
    "group": "插件会自行判断何时接话。和群聊智能插话同时开启时，可能重复回复。建议同一个群只开一处自动接话。",
    "intercept": "插件可能提前结束消息处理。如果原本能用的指令突然没有回应，请检查插件的拦截范围。",
    "model": "插件可能改用其他模型。实际使用的模型和费用可能变化，请核对切换条件。",
    "reminder": "肥鱼助手已有定时提醒。两边设置同一件事可能提醒两次，取消时也要分别检查。",
    "proactive": "插件可能主动发起聊天。多个主动发言功能一起开时，消息可能过多，请核对发送对象和频率。",
    "bili": "肥鱼助手已能读取哔哩哔哩链接。同一条链接可能解析两次，建议只开一处自动解析。",
    "format": "插件会处理发出的回复，可能改变排版或分条。请检查普通回复和系统回执是否完整。",
    "screen": "插件可以获取屏幕画面。它可能有独立的权限设置，请检查哪些人能请求截图。",
    "tools": "插件可能调整模型可用的工具。如果原有工具突然不可用，请检查两边的工具设置。",
    "prompt": "插件可能在提问时补充提示。和现有人格要求不一致时，回答风格可能改变，请检查两边的提示内容。",
    "sessions": "插件能操作其他应用的任务或会话。请单独检查它的授权范围，不要假定它会沿用肥鱼助手的电脑任务权限。",
    "delegate": "一个工具可能代为调用多项功能。建议先设为仅主人私聊，核对插件自己的权限后再决定是否开放。",
    "group_history": "群里没有点名机器人的消息也可能被补入上下文。请核对哪些群需要收集这些内容。",
    "voice": "多个语音回复功能可能重复朗读。建议只让一处生成语音。",
}
# These need a second provider before we claim an overlap.
PEER_ONLY = {"voice"}
LABELS = {
    "memory": "长期记忆",
    "archive": "聊天备份",
    "external": "外部服务",
    "profile": "用户画像",
    "persona": "人格修改",
    "context": "对话历史",
    "group": "群聊接话",
    "intercept": "消息拦截",
    "model": "模型切换",
    "reminder": "提醒",
    "proactive": "主动聊天",
    "bili": "哔哩哔哩解析",
    "format": "回复格式",
    "screen": "屏幕截图",
    "tools": "工具筛选",
    "prompt": "提示词",
    "sessions": "独立任务操作",
    "delegate": "工具转调",
    "group_history": "群聊上下文",
    "voice": "语音回复",
}


def _leaf(node):
    if isinstance(node, ast.Call):
        node = node.func
    return getattr(node, "attr", getattr(node, "id", "")).lower()


class Signals:
    def __init__(self):
        self.hooks, self.methods, self.calls, self.fields = set(), set(), set(), set()
        self.stops = False
        self.stores_chat = False
        self.forwards = False
        self.routing = self.delegate = self.prompt = self.session_tool = False

    def observe(self, tree):
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                hooks = {_leaf(d) for d in node.decorator_list}
                self.hooks.update(hooks)
                self.methods.add(node.name.lower())
                if "llm_tool" in hooks and re.search(r"(?:execute_command|create_session|run_python_code|run_shell_command)(?:_tool)?$", node.name):
                    self.session_tool = True
                if "llm_tool" in hooks and {"tool_name", "tool_args"} <= {arg.arg for arg in node.args.args}:
                    self.delegate = True
                if hooks & {"event_message_type", "on_waiting_llm_request"} and not hooks & {"command", "command_group"}:
                    actions = {_leaf(n) for n in ast.walk(node) if isinstance(n, ast.Call)}
                    self.stops |= "stop_event" in actions
                    self.stores_chat |= bool(actions & {"save_message", "_save_message", "store_message", "insert_message"}) or (
                        "execute" in actions and any(isinstance(n, ast.Constant) and isinstance(n.value, str)
                                                     and "insert into" in n.value.lower() for n in ast.walk(node)))
            elif isinstance(node, ast.Call):
                self.calls.add(_leaf(node))
                if _leaf(node) == "set_provider" and _leaf(getattr(node.func, "value", None)) == "provider_manager":
                    self.routing = True
                if (_leaf(node) == "set_extra" and node.args and isinstance(node.args[0], ast.Constant)
                        and node.args[0].value in ("selected_provider", "selected_model")):
                    self.routing = True
                if _leaf(node) in {"post", "put", "_post"}:
                    self.forwards |= any(isinstance(n, ast.Name) and n.id in {
                        "message_data", "messages", "message_content", "chat_history"
                    } for n in ast.walk(node))
            elif isinstance(node, ast.Attribute):
                self.fields.add(node.attr.lower())
                self.prompt |= node.attr == "system_prompt" and isinstance(node.ctx, ast.Store)

    def schema(self, raw):
        # Only names of declared fields. Never read saved settings or default values.
        def collect(items):
            if isinstance(items, dict):
                for k, v in items.items():
                    if isinstance(v, dict):
                        self.fields.add(k.lower())
                        collect(v.get("items"))
        try:
            collect(json.loads(raw))
        except (ValueError, RecursionError):
            pass

    def result(self):
        hooks, calls = self.hooks, self.calls
        names = " ".join(self.methods | calls | self.fields)
        def has(pattern):
            return bool(re.search(pattern, names))
        request = bool(hooks & {"on_llm_request", "on_waiting_llm_request", "on_agent_begin"})
        messages = bool(hooks & {"event_message_type", "regex"})
        memory = request and has(r"(?:add|save|delete|store|update|write|insert|update_one)_memor|memory_(?:service|store|db|database|manager|backend)|long_term_memory") and has(
            r"recall|retriev|memory_inject|inject_memory|search_memor|save_memor|store_memor|memory_search|memory_store|memory_query")
        cases = {
            "memory": memory,
            "archive": self.stores_chat,
            "external": (messages and self.forwards) or (memory and "_post" in calls and has("api_key")),
            "profile": request and has(r"profile_manager|profile_store|save_user_profile|update_user_profile|build_user_profile|profile_service"),
            "persona": bool(calls & {"update_persona", "delete_persona", "create_persona", "switch_persona"})
                       or has("auto_apply_persona|apply_persona_update|persona_evolution|update_persona_prompt"),
            "context": request and has("trim_context|truncate_history|context_limit|compress_history|trim_history|context_compress"),
            "group": messages and has("should_reply|reply_decision|reply_probability|reply_chance|should_respond|interject"),
            "intercept": self.stops,
            "model": self.routing or (request and has("switch_provider|route_model|apply_context_limit_provider")),
            "reminder": has("schedule_reminder|save_reminders|add_reminder|create_reminder"),
            "proactive": has("proactive_chat|proactive_message|proactive_reply|proactive_config|enable_proactive"),
            "bili": messages and has(r"bilibili|bvid|bili_(?:url|link|video)|parse_bili|resolve_bili|extract_bvid"),
            "format": "on_decorating_result" in hooks and has("strip_markdown|split_message|split_reply|split_sentences|remove_markdown"),
            "screen": bool(calls & {"capture_screen", "take_screenshot", "grab_screen"}) or has("remote_screenshot|screen_capture|screenshot_command"),
            "tools": request and has("filter_bot_tools|filter_tools|remove_llm_tools|disable_tools"),
            "prompt": request and (has("inject_prompt|inject_system_prompt|task_prompt_template|prompt_injection") or (self.prompt and has("persona_provider_id|new_persona|generate_persona|dynamic_persona"))),
            "delegate": self.delegate,
            "sessions": self.session_tool,
            "group_history": messages and request and has("record_from_event|ensure_current_record|collect_group_message"),
            "voice": bool(hooks & {"on_decorating_result", "on_llm_response"}) and has("tts_provider|tts_enabled|generate_tts|tts_on"),
        }
        return [key for key, present in cases.items() if present]


def _sources(folder, files):
    """Share the same bounded, receipt-checked reader for advisory scans."""
    if files is None:
        files = {p.relative_to(folder).as_posix(): None for p in folder.rglob("*") if p.is_file()}
    if any(p.is_symlink() or p.is_junction() for p in (folder, folder.parent)):
        return []
    remaining = 12 * 1024 * 1024
    for name in sorted(files, key=lambda f: f not in ("main.py", "_conf_schema.json")):
        part = Path(name)
        if (part.is_absolute() or part.drive or part.root or ".." in part.parts
                or set(part.parts) & {"tests", "test", "_ffa_wheels", "venv", ".venv"}
                or part.name.startswith("test_") or not (name == "_conf_schema.json" or part.suffix == ".py")):
            continue
        path = folder / part
        try:
            if any(p.is_symlink() or p.is_junction() for p in (folder / x for x in (part, *part.parents))):
                continue
            size = path.stat().st_size
            if size > remaining or size > 2_000_000:
                continue
            raw = path.read_bytes()
            remaining -= len(raw)
            if files[name] is not None and hashlib.sha256(raw).hexdigest() != files[name]:
                continue
            yield name, raw
        except OSError:
            continue


def scan(folder, files=None):
    """Also support legacy installations. Skip unrelated files, dependencies and links."""
    signals = Signals()
    for name, raw in _sources(folder, files):
        try:
            if name == "_conf_schema.json":
                signals.schema(raw)
            else:
                signals.observe(ast.parse(raw))
        except (OSError, SyntaxError, ValueError, RecursionError, OverflowError):
            continue
    return signals.result()


def _output_literals(expr):
    # Follow text construction only. Conditions, comparisons and decorators are not output.
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        yield expr.value
    elif isinstance(expr, ast.JoinedStr):
        for value in expr.values:
            if isinstance(value, ast.Constant):
                yield from _output_literals(value)
    elif isinstance(expr, ast.BinOp) and isinstance(expr.op, (ast.Add, ast.Mod)):
        yield from _output_literals(expr.left)
        yield from _output_literals(expr.right)
    elif isinstance(expr, ast.Call) and _leaf(expr) == "format" and isinstance(expr.func, ast.Attribute):
        yield from _output_literals(expr.func.value)


def _reply_text(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _leaf(node) in {
            "plain_result", "chain_result", "send", "send_message", "reply", "plain",
        }:
            for arg in node.args:
                yield from _output_literals(arg)
            for keyword in node.keywords:
                if keyword.arg in {"text", "message", "content"}:
                    yield from _output_literals(keyword.value)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and "help" in node.name.lower():
            for line in ast.walk(node):
                if isinstance(line, ast.Return):
                    yield from _output_literals(line.value)
        elif isinstance(node, ast.Assign) and any("help" in _leaf(t) for t in node.targets):
            yield from _output_literals(node.value)


_COMMAND_TOKEN = re.compile(r"(?<![\w/.:])/(\w+(?:-\w+)*)(?![\w/.-])")


def command_tokens(text):
    return (match[1] for match in _COMMAND_TOKEN.finditer(text))


def alias_reply_examples(sources, hooks, aliases):
    """Ground automatic fixes in literal plain replies of known entry points."""
    examples = []
    for source in sources.values():
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or node.name not in hooks:
                continue
            # Do not attribute nested callbacks' output to the outer handler.
            todo = list(node.body)
            while todo:
                part = todo.pop()
                if isinstance(part, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                    continue
                todo.extend(ast.iter_child_nodes(part))
                if not isinstance(part, ast.Yield):
                    continue
                call = part.value
                if not (isinstance(call, ast.Call) and _leaf(call) == "plain_result" and len(call.args) == 1
                        and not call.keywords and isinstance(call.args[0], ast.Constant)):
                    continue
                text = call.args[0].value
                if not isinstance(text, str) or len(text) > 1000:
                    continue
                expected = _COMMAND_TOKEN.sub(lambda m: "/" + aliases.get(m[1], m[1]), text)
                if text != expected:
                    examples.append((node.name, text, expected))
    return examples


def alias_help_warnings(folder, row):
    """One advisory per package. Never change help text or command routing."""
    aliases = row.get("aliases")
    files = row.get("files")
    if not aliases or not files:
        return []
    for name, raw in _sources(folder, files):
        if not name.endswith(".py") or b"/" not in raw:
            continue
        try:
            for text in _reply_text(ast.parse(raw)):
                for old in command_tokens(text):
                    if old in aliases:
                        return [f"插件提示里可能仍写着 /{old}。使用这个插件请改发 /{aliases[old]}。"
                                "如有疑问，可到市场插件审核页反馈。"]
        except (SyntaxError, ValueError, RecursionError, OverflowError):
            continue
    return []


# The cache only avoids re-parsing legacy packages on every settings refresh.
# Neither approval nor runtime grants consult these summaries.
def categories(values):
    if not isinstance(values, list):
        return []
    return [key for key in NOTES if key in values]


def profiles(instance, records):
    result = {}
    for name, row in records.items():
        if "features" in row:
            result[name] = categories(row["features"])
            continue
        digest = row.get("sha256", "")
        files = row.get("files")
        if not isinstance(files, dict) or not re.fullmatch("[a-f0-9]{64}", digest):
            continue
        cache = instance / "private" / f"features-v1-{digest}.json"
        try:
            if cache.is_file() and not cache.is_symlink():
                result[name] = categories(json.loads(cache.read_bytes()))
                continue
        except (ValueError, RecursionError, OSError):
            pass
        path = instance / "data"
        if path.is_symlink() or path.is_junction():
            continue
        result[name] = scan(path / "plugins" / name, files)
        try:
            from tempfile import TemporaryDirectory
            with TemporaryDirectory(dir=cache.parent) as temp:
                target = Path(temp) / "profile.json"
                target.write_text(json.dumps(result[name]), encoding="utf8")
                target.replace(cache)
        except OSError:
            pass
    return result


def interactions(name, features, installed):
    return {key: sorted(other for other, existing in installed.items() if other != name and key in existing)
            for key in categories(features)}


def warnings(matches, labels=None):
    notes = []
    for key in sorted(matches, key=lambda k: k not in {"external", "memory", "sessions", "delegate", "screen"}):
        peers = matches[key]
        if not peers and key in PEER_ONLY:
            continue
        title = ""
        if peers and labels:
            titles = [labels[peer] for peer in peers if peer in labels]
            if titles:
                title = "、".join(titles[:2]) + (" 等" if len(titles) > 2 else "") + " 也涉及" + LABELS[key] + "。"
        notes.append(title + NOTES[key])
    return notes


def facts(matches):
    # Send only bounded, locally authored categories. No identifiers or free text
    # from the plugin, its users, tools or settings belong in a model prompt.
    return [{"功能": LABELS[key], "其他同类插件数": len(peers),
             "需留意": NOTES[key] if peers or key not in PEER_ONLY else "未发现其他同类插件"}
            for key, peers in matches.items()]


def signature(matches):
    return hashlib.sha256(json.dumps(matches, sort_keys=True).encode()).hexdigest()
