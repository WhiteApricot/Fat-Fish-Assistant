"""A small interpreter for reviewed, pure, single-message string transforms.

Python syntax is parsed only. No code objects, imports, attribute reads, callbacks,
patterns, loops, external names, or values other than plain strings/ints/bools.
"""
import ast
from contextlib import contextmanager
from copy import copy
from functools import lru_cache
import operator
from types import SimpleNamespace


_LIMIT = 8192
_COMPARE = {
    ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt,
    ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b,
}
_METHODS = {
    "lower": (0, 0), "upper": (0, 0), "strip": (0, 1), "lstrip": (0, 1),
    "rstrip": (0, 1), "startswith": (1, 3), "endswith": (1, 3),
    "replace": (2, 3), "removeprefix": (1, 1), "removesuffix": (1, 1),
    "find": (1, 3), "rfind": (1, 3), "count": (1, 3),
}
_ALLOWED = (
    ast.Assign, ast.Return, ast.If, ast.Name, ast.Store, ast.Load, ast.Constant,
    ast.Compare, *_COMPARE, ast.BoolOp, ast.And, ast.Or, ast.UnaryOp, ast.Not,
    ast.USub, ast.BinOp, ast.Add, ast.Sub, ast.Subscript, ast.Slice, ast.Call,
    ast.Attribute, ast.IfExp,
)


def _require(condition):
    if not condition:
        raise ValueError("Unsupported text adapter")


def _bounded(value):
    _require(type(value) is bool or (type(value) is str and len(value) <= _LIMIT)
             or (type(value) is int and abs(value) <= _LIMIT))
    return value


@lru_cache(maxsize=64)
def _parse(code):
    tree = ast.parse(code)
    _require(len(tree.body) == 1 and isinstance(tree.body[0], ast.FunctionDef))
    fn = tree.body[0]
    args = fn.args
    _require(fn.name == "adapt" and not fn.decorator_list and not fn.returns
             and not getattr(fn, "type_params", ()) and not args.posonlyargs
             and not args.vararg and not args.kwarg and not args.kwonlyargs
             and not args.defaults and len(args.args) == 1 and args.args[0].arg == "text"
             and not args.args[0].annotation)
    nodes = [node for stmt in fn.body for node in ast.walk(stmt)]
    _require(len(nodes) <= 200)
    methods = {n.func for n in nodes if isinstance(n, ast.Call)}
    for node in nodes:
        _require(isinstance(node, _ALLOWED))
        if isinstance(node, ast.Name):
            _require(not node.id.startswith("_"))
        elif isinstance(node, ast.Constant):
            _bounded(node.value)
        elif isinstance(node, ast.Assign):
            _require(len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
                     and node.targets[0].id != "len")
        elif isinstance(node, ast.Return):
            _require(node.value is not None)
        elif isinstance(node, ast.Attribute):
            _require(node in methods and node.attr in _METHODS)
        elif isinstance(node, ast.Call):
            _require(not node.keywords)
            if isinstance(node.func, ast.Attribute) and node.func.attr in _METHODS:
                lo, hi = _METHODS[node.func.attr]
                _require(lo <= len(node.args) <= hi)
            else:
                _require(isinstance(node.func, ast.Name) and node.func.id == "len"
                         and len(node.args) == 1)
    _require(_returns(fn.body))
    return fn.body


def _returns(block):
    return any(isinstance(n, ast.Return) or
               isinstance(n, ast.If) and _returns(n.body) and _returns(n.orelse)
               for n in block)


def validate(code: str) -> None:
    _require(type(code) is str and len(code) <= 4096)
    try:
        _parse(code)
    except (SyntaxError, RecursionError, OverflowError, UnicodeError) as exc:
        raise ValueError("Invalid text adapter") from exc


def _method(text, name, args):
    _require(type(text) is str)
    if name == "replace":
        old, new = args[:2]
        _require(type(old) is str and type(new) is str)
        count = args[2] if len(args) == 3 else -1
        # Bound the allocation *before* replacing even an empty needle.
        if len(new) > len(old):
            n = text.count(old)
            size = len(text) + (n if count < 0 else min(n, count)) * (len(new) - len(old))
            _require(size <= _LIMIT)
    return _bounded(getattr(str, name)(text, *args))


def run(code: str, text: str) -> str:
    validate(code)
    _require(type(text) is str and len(text) <= _LIMIT)
    env = {"text": text}

    def expr(n):
        if isinstance(n, ast.Name):
            return env[n.id]
        if isinstance(n, ast.Constant):
            return n.value
        if isinstance(n, ast.Call):
            args = [expr(a) for a in n.args]
            if isinstance(n.func, ast.Name):
                return len(args[0])
            return _method(expr(n.func.value), n.func.attr, args)
        if isinstance(n, ast.Subscript):
            index = n.slice
            if isinstance(index, ast.Slice):
                return expr(n.value)[slice(*(expr(i) if i else None
                                            for i in (index.lower, index.upper, index.step)))]
            return expr(n.value)[expr(index)]
        if isinstance(n, ast.IfExp):
            return expr(n.body if expr(n.test) else n.orelse)
        if isinstance(n, ast.UnaryOp):
            value = expr(n.operand)
            return not value if isinstance(n.op, ast.Not) else _bounded(-value)
        if isinstance(n, ast.BinOp):
            left, right = expr(n.left), expr(n.right)
            return _bounded(left + right if isinstance(n.op, ast.Add) else left - right)
        if isinstance(n, ast.BoolOp):
            for item in n.values:
                value = expr(item)
                if bool(value) == isinstance(n.op, ast.Or):
                    break
            return value
        if isinstance(n, ast.Compare):
            left = expr(n.left)
            for op, rhs in zip(n.ops, n.comparators):
                right = expr(rhs)
                if not _COMPARE[type(op)](left, right):
                    return False
                left = right
            return True
        raise ValueError("Invalid expression")

    def block(nodes):
        for stmt in nodes:
            if isinstance(stmt, ast.Assign):
                env[stmt.targets[0].id] = expr(stmt.value)
            elif isinstance(stmt, ast.Return):
                return expr(stmt.value)
            else:
                result = block(stmt.body if expr(stmt.test) else stmt.orelse)
                if result is not None:
                    return result
        return None

    try:
        result = block(_parse(code))
        _require(type(result) is str)
        return result
    except (TypeError, LookupError, RecursionError, OverflowError) as exc:
        raise ValueError("Invalid text adapter input") from exc


@contextmanager
def before_handler(event, plan, category):
    """Scope an approved transform to one iterator step, after native filters."""
    original = event.message_str
    phase = plan.get("phase")
    replacement = None
    proceed = True
    if phase in ("input", "guard") and type(original) is str:
        try:
            value = run(plan.get("code"), original)
            command = (category == "command" or event.get_extra("_ffa_reply_is_command")
                       or original.lstrip().startswith(("/", "／")))
            if phase == "guard":
                proceed = bool(command or category != "listener" or value)
            elif value.strip() and value != original:
                # A native command may already have lost its wake prefix. Never
                # turn ordinary input into a command or switch a command's name.
                if command:
                    if original.split()[:1] == value.split()[:1]:
                        replacement = value
                elif not value.lstrip().startswith(("/", "／")):
                    replacement = value
        except ValueError:
            pass
    if replacement is not None:
        event.message_str = replacement
    try:
        yield proceed
    finally:
        if replacement is not None:
            event.message_str = original


def verify_case(phase, code, kinds, text, expected):
    """Require model examples to match the effective dispatch behavior as well as the code."""
    _require(run(code, text) == expected)
    if phase == "output":
        _require(expected.strip())
        return
    _require(phase in ("input", "guard"))
    # AstrBot's StarRequestSubStage classifies regex filters as commands too.
    category = "command" if {"command", "command_group", "regex"}.intersection(kinds) else "listener"
    if phase == "guard":
        _require(category == "listener" and expected in ("", text))
    event = SimpleNamespace(message_str=text, get_extra={}.get)
    with before_handler(event, {"phase": phase, "code": code}, category) as proceed:
        _require((event.message_str if proceed else "") == expected)


def after_handler(event, plan, previous):
    """Change only a newly yielded plain reply. Keep mixed media and stop flags."""
    from astrbot.core.message.components import Plain
    from astrbot.core.message.message_event_result import MessageEventResult

    result = event.get_result()
    if result is previous or not isinstance(result, MessageEventResult):
        return
    if not result.chain or len(result.chain) != 1 or type(result.chain[0]) is not Plain:
        return
    try:
        original = result.chain[0].text
        value = run(plan.get("code"), original)
        if not value.strip() or value == original:
            return
        updated = copy(result)
        updated.chain = [Plain(value)]
        event.set_result(updated)
    except (TypeError, ValueError, AttributeError):
        pass
