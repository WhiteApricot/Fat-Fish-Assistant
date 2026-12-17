"""Deterministic local data-path bindings for verified module-level state files."""
import ast
import hashlib
import json
from pathlib import Path
import re
import sys
import tempfile
from types import ModuleType

from fat_fish_management.plugin_inventory import checksum, fingerprint, identifier
from fat_fish_management.plugin_storage_adapter import _regular


def bindings(tree, files):
    """Only unbundled module-level paths with a direct write in a function."""
    roots = {"Path(__file__).parent", "Path(__file__).resolve().parent"}
    leaves = {}
    occupied = {key.casefold() for key in files}
    for line in tree.body:
        if not (isinstance(line, ast.Assign) and len(line.targets) == 1
                and isinstance(line.targets[0], ast.Name)):
            continue
        name = line.targets[0].id
        expr = line.value
        if (re.fullmatch("[A-Z][A-Z_0-9]{0,63}", name) and isinstance(expr, ast.BinOp)
                and isinstance(expr.op, ast.Div) and ast.unparse(expr.left) in roots
                and isinstance(expr.right, ast.Constant) and isinstance(expr.right.value, str)):
            leaf = expr.right.value
            if (re.fullmatch(r"[\w-]{1,80}\.(json|jsonl|sqlite3?|db|txt|csv|ya?ml)", leaf)
                    and not Path(leaf).is_reserved() and leaf.casefold() not in occupied):
                leaves[name] = leaf
    if not leaves:
        return {}
    found = {}
    for fn in tree.body:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        for call in ast.walk(fn):
            if not isinstance(call, ast.Call):
                continue
            if isinstance(call.func, ast.Attribute) and call.func.attr in ("write_text", "write_bytes"):
                target = call.func.value
            elif (isinstance(call.func, ast.Name) and call.func.id == "open" and call.args):
                mode = call.args[1] if len(call.args) > 1 else next(
                    (x.value for x in call.keywords if x.arg == "mode"), None)
                if not (isinstance(mode, ast.Constant) and isinstance(mode.value, str)
                        and set(mode.value) & set("wax+")):
                    continue
                target = call.args[0]
            elif ast.unparse(call.func) == "sqlite3.connect" and call.args:
                target = call.args[0]
            else:
                continue
            if isinstance(target, ast.Name) and target.id in leaves:
                found[target.id] = leaves[target.id]
    return found


def identity(proposal):
    return hashlib.sha256(json.dumps(proposal, sort_keys=True).encode()).hexdigest()


_LEAF = r"[\w-]{1,80}\.(json|jsonl|sqlite3?|db|txt|csv|ya?ml)"


def local_code(scope):
    """Generate the complete deterministic mapping without a model or source upload."""
    if not isinstance(scope, dict) or not scope:
        raise ValueError("缺少数据文件范围")
    items = []
    for key in sorted(scope):
        leaf = scope[key]
        if (not isinstance(key, str) or not key.isidentifier() or not isinstance(leaf, str)
                or not re.fullmatch(_LEAF, leaf) or Path(leaf).is_reserved()):
            raise ValueError("数据文件范围无效")
        items.append(f"{json.dumps(key, ensure_ascii=True)}: data_dir / {json.dumps(leaf, ensure_ascii=True)}")
    code = "def adapt(data_dir):\n    return {" + ", ".join(items) + "}"
    validate(code, scope)
    return code


def validate(code, scope):
    """Interpret just the returned dictionary. Nothing in model text is executed."""
    if not isinstance(code, str) or len(code) > 4096:
        raise ValueError("适配结果无效")
    tree = ast.parse(code)
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef):
        raise ValueError("只接受单个函数")
    fn = tree.body[0]
    if (fn.decorator_list or fn.returns or getattr(fn, "type_params", None)
            or fn.name != "adapt" or ast.unparse(fn.args) != "data_dir"
            or len(fn.body) != 1 or not isinstance(fn.body[0], ast.Return)
            or not isinstance(fn.body[0].value, ast.Dict)):
        raise ValueError("只接受数据文件映射")
    mapping = fn.body[0].value
    result = {}
    for key, value in zip(mapping.keys, mapping.values):
        if not (isinstance(key, ast.Constant) and isinstance(key.value, str)
                and key.value in scope and key.value not in result
                and isinstance(value, ast.BinOp) and isinstance(value.op, ast.Div)
                and isinstance(value.left, ast.Name) and value.left.id == "data_dir"
                and isinstance(value.right, ast.Constant) and value.right.value == scope[key.value]):
            raise ValueError("映射超出批准范围")
        result[key.value] = value.right.value
    if not scope or result != scope:
        raise ValueError("未覆盖所有数据文件")
    return result


def trial(code, scope):
    mapping = validate(code, scope)
    with tempfile.TemporaryDirectory() as scratch:
        folder = Path(scratch)
        for key, name in mapping.items():
            (folder / name).write_bytes(key.encode())
        for key, name in mapping.items():
            if (folder / name).read_bytes() != key.encode():
                raise ValueError("独立读写测试未通过")


def apply(instance, name, row, module):
    directory = instance / "data/plugins" / identifier(name)
    source_file = directory / "main.py"
    if (not isinstance(module, ModuleType) or module.__name__ != f"data.plugins.{name}.main"
            or sys.modules.get(module.__name__) is not module or Path(module.__file__).absolute() != source_file):
        raise ValueError("无法核验模块来源")
    files = fingerprint(directory)
    if (checksum(files) != row["sha256"] or files != row["files"]
            or bindings(ast.parse(source_file.read_bytes()), files) != row["data_bindings"]):
        raise ValueError("受管插件或文件范围已变化")
    mapping = validate(row.get("data_code") or local_code(row["data_bindings"]), row["data_bindings"])
    folder = instance
    _regular(folder, True)
    for part in ("data", "plugin_data", name):
        folder /= part
        folder.mkdir(exist_ok=True)
        _regular(folder, True)
    updated = {}
    for key, leaf in mapping.items():
        target = folder / leaf
        if vars(module).get(key) not in (directory / leaf, target):
            raise ValueError("插件自行调整了数据路径")
        try:
            _regular(target, False)
        except FileNotFoundError:
            pass
        updated[key] = target
    vars(module).update(updated)


def verified(record):
    try:
        local_code(record["proposal"]["data_bindings"])
        return True
    except (ValueError, KeyError, TypeError, RecursionError):
        return False


def attach(instance, row, previous):
    if not row.get("data_bindings"):
        return
    code = local_code(row["data_bindings"])
    trial(code, row["data_bindings"])
    row["data_code"] = code


def authorize(instance, name, digest, token):
    raise ValueError("本机已自动处理可确定的数据路径，无需发送源码生成适配。")
