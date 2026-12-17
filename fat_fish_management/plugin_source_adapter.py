"""Deterministic local adapters for computed image paths in immutable plugins.

Interpret only a total Python string predicate. No imports, eval, filesystem
access or host objects are available to generated functions.
"""
import ast
import asyncio
import hashlib
import re

from fat_fish_management.plugin_inventory import fingerprint
from fat_fish_management.plugin_overlay import UnavailablePlan


def evidence(path, *, legacy=False):
    """Return only a proven output expression, never the enclosing user code."""
    if not (isinstance(path, ast.Call) and ast.unparse(path.func) == "os.path.join"
            and len(path.args) == 2 and not path.keywords):
        return
    expr = path.args[1]
    if isinstance(expr, ast.JoinedStr) and len(expr.values) == 3:
        left, field, right = expr.values
        if not (isinstance(field, ast.FormattedValue) and field.conversion == -1
                and field.format_spec is None):
            return
        field = field.value
    elif (not legacy and isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add)
          and isinstance(expr.left, ast.BinOp) and isinstance(expr.left.op, ast.Add)):
        left, field, right = expr.left.left, expr.left.right, expr.right
        if (isinstance(field, ast.Call) and isinstance(field.func, ast.Name)
                and field.func.id == "str" and len(field.args) == 1 and not field.keywords):
            field = field.args[0]
    elif (not legacy and isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute)
          and expr.func.attr == "format" and isinstance(expr.func.value, ast.Constant)
          and isinstance(expr.func.value.value, str) and len(expr.args) == 1 and not expr.keywords):
        prefix, sep, suffix = expr.func.value.value.partition("{}")
        if not sep:
            return
        left, field, right = ast.Constant(prefix), expr.args[0], ast.Constant(suffix)
    else:
        return
    if not (isinstance(left, ast.Constant) and isinstance(right, ast.Constant)
            and isinstance(left.value, str) and isinstance(right.value, str)
            and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,23}[-_]", left.value)
            and re.fullmatch(r"[A-Za-z0-9_-]{0,20}\.(?:png|jpg|jpeg|webp|gif)", right.value)
            and isinstance(field, ast.Name)):
        return
    return left.value, right.value


def _clauses(node):
    """Prove equivalence on simple names, including all branches of an OR."""
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        for branch in node.values:
            yield from _clauses(branch)
        return
    if not isinstance(node, ast.BoolOp) or not isinstance(node.op, ast.And) or len(node.values) != 2:
        raise ValueError("expected conjunction")
    pair = {}
    for term in node.values:
        if not (isinstance(term, ast.Call) and isinstance(term.func, ast.Attribute)
                and isinstance(term.func.value, ast.Name) and term.func.value.id == "name"
                and term.func.attr in ("startswith", "endswith") and len(term.args) == 1
                and not term.keywords and isinstance(term.args[0], ast.Constant)
                and isinstance(term.args[0].value, str)):
            raise ValueError("invalid expression")
        pair[term.func.attr] = term.args[0].value
    if len(pair) != 2:
        raise ValueError("incomplete predicate")
    yield pair["startswith"], pair["endswith"]


def compile_route(code, pairs):
    if not isinstance(code, str) or len(code) > 3000:
        raise ValueError("invalid adapter")
    try:
        tree = ast.parse(code)
    except (SyntaxError, RecursionError) as exc:
        raise ValueError("invalid adapter syntax") from exc
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef):
        raise ValueError("invalid function")
    fn = tree.body[0]
    if (fn.name != "matches" or fn.decorator_list or fn.returns or getattr(fn, "type_params", ())
            or ast.unparse(fn.args) != "name" or len(fn.body) != 1
            or not isinstance(fn.body[0], ast.Return)):
        raise ValueError("invalid signature")
    rules = tuple(_clauses(fn.body[0].value))
    if sorted(rules) != sorted(set(pairs)):
        raise ValueError("generated scope differs from source")
    return rules


def digest(code):
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


async def prepare(instance, directory, row, installed=None):
    """Use the existing receipt format without sending any source to a model."""
    if await asyncio.to_thread(fingerprint, directory) != row["files"]:
        raise UnavailablePlan()
    pairs = sorted({pair for values in row["pending_patterns"].values() for pair in values})
    if not pairs:
        raise UnavailablePlan()
    code = "def matches(name):\n    return " + " or ".join(
        f"(name.startswith({prefix!r}) and name.endswith({suffix!r}))"
        for prefix, suffix in pairs
    )
    if len(code) > 3000:
        raise UnavailablePlan()
    compile_route(code, pairs)
    row.update(route_code=code, route_digest=digest(code), route_local=True)
    del row["pending_patterns"]
