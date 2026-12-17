"""Verify a host regression without importing or executing a candidate plugin."""
import ast
import logging
from types import FunctionType, SimpleNamespace

log = logging.getLogger(__name__)


def _unconditional(fn, event):
    """Only prove a literal first action. Branches and possible handoffs need review."""
    body = fn.body[1:] if ast.get_docstring(fn) is not None else fn.body
    if not body or not isinstance(body[0], ast.Expr):
        return False
    call = body[0].value
    if not (isinstance(call, ast.Call) and ast.unparse(call.func) == event + ".should_call_llm"
            and not call.keywords and len(call.args) == 1
            and isinstance(call.args[0], ast.Constant) and call.args[0].value is True):
        return False
    for stmt in body[1:]:
        for n in ast.walk(stmt):
            if isinstance(n, ast.Attribute) and n.attr in {"should_call_llm", "call_llm", "request_llm"}:
                return False
            if isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", None)) == "ProviderRequest":
                return False
    return True


def _generates_reply(cls, fn):
    """Follow only calls on the same instance, never unrelated helpers or imports."""
    methods = {m.name: m for m in cls.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))}
    todo, seen = [fn], set()
    while todo:
        method = todo.pop()
        if method in seen:
            continue
        seen.add(method)
        args = method.args.posonlyargs + method.args.args
        if not args:
            continue
        nodes = list(method.body)
        while nodes:
            node = nodes.pop()
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                continue
            nodes.extend(ast.iter_child_nodes(node))
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                target = node.func
                if target.attr in {"text_chat", "llm_generate", "generate_text"}:
                    return True
                if (isinstance(target.value, ast.Name) and target.value.id == args[0].arg
                        and target.attr in methods):
                    todo.append(methods[target.attr])
    return False


def chat_findings(tree):
    """A potential global override is L3 until the current native pipeline confirms it."""
    symbols = {(s.module, a.name) for s in tree.body if isinstance(s, ast.ImportFrom) and not s.level
               for a in s.names if not a.asname}
    native = {("astrbot.api.event", "filter"), ("astrbot.api.star", "Star")} <= symbols
    stars = [s for s in tree.body if isinstance(s, ast.ClassDef)
             and any(ast.unparse(b) == "Star" for b in s.bases)]
    # A gate alone may be a temporary guard. Require independent evidence of
    # replacement generation, and exclude modules that restore the default path.
    restores = any(isinstance(n, ast.Attribute) and
                   ((n.attr == "call_llm" and isinstance(n.ctx, ast.Store)) or n.attr == "request_llm")
                   for n in ast.walk(tree))
    switches = sum(isinstance(n, ast.Attribute) and n.attr == "should_call_llm" for n in ast.walk(tree))
    for cls in stars:
        for fn in cls.body:
            if not isinstance(fn, ast.AsyncFunctionDef) or len(fn.decorator_list) != 1:
                continue
            d = fn.decorator_list[0]
            if not (isinstance(d, ast.Call) and ast.unparse(d.func) == "filter.event_message_type"
                    and len(d.args) == 1 and ast.unparse(d.args[0]) == "filter.EventMessageType.ALL"
                    and all(k.arg == "priority" and isinstance(k.value, ast.Constant) for k in d.keywords)):
                continue
            args = fn.args.posonlyargs + fn.args.args
            if len(args) != 2:
                continue
            event = args[1].arg
            for n in ast.walk(fn):
                if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                        and n.func.attr == "should_call_llm" and isinstance(n.func.value, ast.Name)
                        and n.func.value.id == event
                        and n.args and isinstance(n.args[0], ast.Constant) and n.args[0].value is True):
                    finding = dict(file="main.py", line=n.lineno, capability="chat_override")
                    if (native and len(stars) == 1 and not restores and switches == 1
                            and len(cls.bases) == 1 and not cls.keywords
                            and all(isinstance(d, ast.Call) and ast.unparse(d.func) in {"register", "star.register"}
                                    for d in cls.decorator_list)
                            and _unconditional(fn, event) and _generates_reply(cls, fn)):
                        finding["probe"] = "default_chat"
                    yield finding
                    break


async def _compare():
    from astrbot.core.pipeline.process_stage.stage import ProcessStage
    from astrbot.core.platform.astr_message_event import AstrMessageEvent, MessageType, PlatformMetadata

    # Keep the real host branch and event setter. The private globals copy prevents
    # the probe from entering any live conversation waiter or third-party filter.
    method = ProcessStage.process
    process = FunctionType(method.__code__, dict(method.__globals__, FILTERS=(), USER_SESSIONS={}),
                           closure=method.__closure__)

    async def count(suppress):
        calls = []

        async def handler(event):
            if suppress:
                event.should_call_llm(True)
            yield None

        async def agent(event):
            calls.append(True)
            yield None

        msg = SimpleNamespace(type=MessageType.FRIEND_MESSAGE, sender=SimpleNamespace(nickname="probe", user_id="probe"),
                              message=[], message_str="probe", raw_message={}, group_id="", self_id="local",
                              session_id="probe", message_id="probe")
        event = AstrMessageEvent("probe", msg, PlatformMetadata("aiocqhttp", "probe", "probe"), "probe")
        event.is_at_or_wake_command = True
        event.set_extra("activated_handlers", ["probe"])
        stage = SimpleNamespace(ctx=SimpleNamespace(astrbot_config={"provider_settings": {"enable": True}}),
                                star_request_sub_stage=SimpleNamespace(process=handler),
                                agent_sub_stage=SimpleNamespace(process=agent))
        async for _ in process(stage, event):
            pass
        return len(calls)

    return await count(False), await count(True)


async def verify(manager, row):
    """Bind verified evidence into the reviewed package, including on automatic resume."""
    findings = [item for item in row["review"] if item.get("probe") == "default_chat"]
    if len(findings) != 1 or row.get("adjustment") or row.get("aliases"):
        # A separately proposed change must be verified before drawing conclusions.
        return
    try:
        if manager.config["provider_settings"].get("enable", True) is not True:
            return
        before, after = await _compare()
    except Exception as error:
        log.info("Native chat probe unavailable (%s), retaining manual review", type(error).__name__)
        return
    if (before, after) == (1, 0):
        findings[0]["capability"] = "verified_chat_loss"
        findings[0]["evidence"] = {"version": 1, "before": before, "after": after,
                                   "incompatible": "global_suppression"}
