"""Source-assisted adapters for computed image paths in immutable plugins.

Interpret only a total Python string predicate. No imports, eval, filesystem
access or host objects are available to generated functions.
"""
import ast
import asyncio
import hashlib
import re

from fat_fish_management.plugin_inventory import fingerprint
from fat_fish_management.plugin_overlay import UnavailablePlan


def evidence(path):
    """Return only a proven output expression, never the enclosing user code."""
    if not (isinstance(path, ast.Call) and ast.unparse(path.func) == "os.path.join"
            and len(path.args) == 2 and not path.keywords):
        return
    expr = path.args[1]
    if not isinstance(expr, ast.JoinedStr) or len(expr.values) != 3:
        return
    left, field, right = expr.values
    if not (isinstance(left, ast.Constant) and isinstance(right, ast.Constant)
            and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,23}[-_]", left.value)
            and re.fullmatch(r"[A-Za-z0-9_-]{0,20}\.(?:png|jpg|jpeg|webp|gif)", right.value)
            and isinstance(field, ast.FormattedValue) and isinstance(field.value, ast.Name)
            and field.conversion == -1 and field.format_spec is None):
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
    tree = ast.parse(code)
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


async def generate(instance, directory, row, patterns):
    from fat_fish.external_platform.dsh_launcher import configured_dsh, SessionScope

    async def current():
        return await asyncio.to_thread(fingerprint, directory) == row["files"]

    pairs = sorted({pair for values in patterns.values() for pair in values})
    snippets = [f'image.save(os.path.join(os.path.dirname(__file__), f"{a}{{value}}{b}"))'
                for a, b in pairs]
    prompt = (
        "为安装目录只读的 AstrBot 插件写一个独立 Python 适配函数，识别需要转到数据目录的临时图片名。"
        "以下是从插件源码提取并匿名化的输出语句，变量名已替换。仅返回 Python 源码，不要 Markdown，不要调用工具。"
        "签名 def matches(name):，函数体只写一条 return。每种文件名使用 name.startswith(完整固定前缀) "
        "and name.endswith(完整固定后缀)，不同条件组用 or 连接。宿主另行验证路径和资源。\n"
        + "\n".join(snippets)
    )
    try:
        if len(pairs) > 12 or not await current():
            raise UnavailablePlan()
        worker = configured_dsh(scratch_root=instance / "private")
        scope = SessionScope("market", "local", "source-adapter", row["sha256"])
        if worker is None:
            raise UnavailablePlan()
        code = await asyncio.wait_for(worker._complete(scope, prompt, current), timeout=80)
        if not isinstance(code, str) or not await current():
            raise UnavailablePlan()
        code = code.strip().removeprefix("```python").removesuffix("```").strip()
        compile_route(code, pairs)
        return code
    except Exception as exc:
        raise UnavailablePlan() from exc


def digest(code):
    return hashlib.sha256(code.encode("utf-8")).hexdigest()



async def prepare(instance, directory, row, installed=None):
    patterns = row["pending_patterns"]
    if (installed and installed.get("sha256") == row["sha256"] and installed.get("route_code")
            and installed.get("route_digest") == digest(installed["route_code"])):
        code = installed["route_code"]
        compile_route(code, [p for pairs in patterns.values() for p in pairs])
    else:
        code = await generate(instance, directory, row, patterns)
    row.update(route_code=code, route_digest=digest(code))
    del row["pending_patterns"]
