"""Redirect verified plugin-local image outputs without editing modules on disk."""
import ast
import hashlib
import os
from pathlib import Path
import re
import stat
import sys
from types import ModuleType

from fat_fish_management.plugin_inventory import checksum, fingerprint, identifier


_IMAGE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,95}\.(?:png|jpg|jpeg|webp|gif)", re.I | re.ASCII)
_ROOT = "os.path.dirname(__file__)"


def _join(node):
    if (isinstance(node, ast.Call) and ast.unparse(node.func) == "os.path.join"
            and len(node.args) == 2 and not node.keywords):
        filename = node.args[1]
        if (isinstance(filename, ast.Constant) and isinstance(filename.value, str)
                and _IMAGE.fullmatch(filename.value) and not Path(filename.value).is_reserved()):
            return ast.unparse(node.args[0]), filename.value
    return None, None


def _assignments(node):
    for part in ast.walk(node):
        if isinstance(part, ast.Assign) and len(part.targets) == 1:
            yield ast.unparse(part.targets[0]), part.value


def _roots(tree, main, key, files):
    """Trace a sibling asset back to a constructor passed the package directory."""
    imports = {a.name for n in main.body if isinstance(n, ast.ImportFrom)
               and n.level == 1 and n.module == key[:-3] for a in n.names if not a.asname}
    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef) or (tree is not main and cls.name not in imports):
            continue
        if not any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
                   and n.func.id == cls.name and len(n.args) == 1 and ast.unparse(n.args[0]) == _ROOT
                   for n in ast.walk(main)):
            continue
        for fn in cls.body:
            if not isinstance(fn, ast.FunctionDef) or fn.name != "__init__" or len(fn.args.args) != 2:
                continue
            for target, value in _assignments(fn):
                parent, asset = _join(value)
                if parent == fn.args.args[1].arg and asset in files and target.startswith("self."):
                    yield cls, f"os.path.dirname({target})"


def _outputs(scope, root, dynamic, legacy):
    for fn in scope.body:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        images = {name for name, value in _assignments(fn) if isinstance(value, ast.Call)
                  and ast.unparse(value.func) in {"Image.open", "Image.new", "PIL.Image.open", "PIL.Image.new"}}
        for part in ast.walk(fn):
            if not isinstance(part, ast.Call) or not isinstance(part.func, ast.Attribute):
                continue
            if part.func.attr != "save" or ast.unparse(part.func.value) not in images or not part.args:
                continue
            path = part.args[0]
            if isinstance(path, ast.Name):
                values = [v for k, v in _assignments(fn) if k == path.id and v.lineno < part.lineno]
                if len(values) != 1:
                    continue
                path = values[0]
            parent, name = _join(path)
            if parent == root:
                yield name
            elif (dynamic is not None and isinstance(path, ast.Call) and path.args
                  and ast.unparse(path.args[0]) == root):
                from fat_fish_management.plugin_source_adapter import evidence
                pair = evidence(path, legacy=legacy)
                if pair:
                    dynamic.add(pair)


def detect(directory, files, *, patterns=None, legacy=False):
    """Find fixed local image outputs and optional proven dynamic patterns."""
    directory = Path(directory)
    if "main.py" not in files or directory.is_symlink() or directory.is_junction():
        return None
    trees = {}
    outputs = {}
    occupied = {key.casefold() for key in files}
    for key, digest in files.items():
        if not key.endswith(".py") or not key[:-3].isidentifier():
            continue
        path = directory / key
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 2 * 1024 * 1024:
            return None
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            return None
        if key == "main.py" or b".save" in data:
            try:
                trees[key] = ast.parse(data)
            except (SyntaxError, ValueError, RecursionError):
                return None
    for key, tree in trees.items():
        if not any(isinstance(n, ast.Import) and any(a.name == "os" and not a.asname for a in n.names)
                   for n in tree.body):
            continue
        if not any(isinstance(n, ast.Attribute) and n.attr == "save" for n in ast.walk(tree)):
            continue
        scopes = [(tree, _ROOT), *((c, _ROOT) for c in tree.body if isinstance(c, ast.ClassDef))]
        scopes.extend(_roots(tree, trees["main.py"], key, files))
        dynamic = set() if patterns is not None else None
        names = {name for scope, root in scopes for name in _outputs(scope, root, dynamic, legacy)
                 if name.casefold() not in occupied}
        if dynamic:
            patterns[key] = sorted(dynamic)
        if names:
            outputs[key] = sorted(names)
    return outputs or None


def _regular(path, directory):
    info = path.lstat()
    if (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or (not stat.S_ISDIR(info.st_mode) if directory
                else not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)):
        raise ValueError("插件图片路径包含链接或特殊文件")


class _Path:
    def __init__(self, instance, directory, outputs, rules=(), assets=()):
        self.directory = str(directory)
        self.rules = rules
        self.assets = frozenset(key.casefold() for key in assets)
        self.instance = instance
        self.outputs = {str(directory / name): name for name in outputs}
        self.plugin = directory.name

    def __getattr__(self, key):
        return getattr(os.path, key)

    def join(self, *args):
        original = os.path.join(*args)
        name = self.outputs.get(original)
        if name is None and self.rules and type(original) is str:
            parent, leaf = os.path.split(original)
            if (parent == self.directory and _IMAGE.fullmatch(leaf)
                    and leaf.casefold() not in self.assets and not Path(leaf).is_reserved()
                    and any(leaf.startswith(a) and leaf.endswith(b) and len(leaf) > len(a) + len(b)
                            for a, b in self.rules)):
                name = leaf
        if name is None:
            return original
        folder = self.instance
        _regular(folder, True)
        for key in ("data", "plugin_data", self.plugin):
            folder /= key
            folder.mkdir(exist_ok=True)
            _regular(folder, True)
        dest = folder / name
        try:
            _regular(dest, False)
        except FileNotFoundError:
            pass
        return str(dest)


class _LocalOS:
    def __init__(self, path):
        self.path = path

    def __getattr__(self, key):
        return getattr(os, key)


def apply(instance, directory, row, module):
    """Install only in the loaded package, after its approval has been verified."""
    if row.get("adapter") != "data_directory":
        return
    directory = Path(directory).absolute()
    instance = Path(instance).absolute()
    name = identifier(row["name"])
    expected = row.get("managed_storage")
    if expected is None or directory != instance / "data/plugins" / name:
        raise ValueError("插件图片适配目录与收据不符")
    for path in (instance, instance / "data", directory.parent, directory):
        _regular(path, True)
    files = fingerprint(directory)
    patterns = {} if row.get("route_code") else None
    if (files != row.get("files") or checksum(files) != row.get("sha256")
            or (detect(directory, files, patterns=patterns, legacy=not row.get("route_local")) or {}) != expected):
        raise ValueError("插件图片适配证据与安装包不符")
    if patterns is not None:
        from fat_fish_management.plugin_source_adapter import compile_route, digest
        if not patterns or digest(row["route_code"]) != row.get("route_digest"):
            raise ValueError("图片适配文件已变化")
        rules = compile_route(row["route_code"], [p for pairs in patterns.values() for p in pairs])
    elif not expected:
        raise ValueError("缺少图片适配方案")
    package = f"data.plugins.{name}"
    if (not isinstance(module, ModuleType) or module.__name__ != package + ".main"
            or Path(vars(module).get("__file__") or "").absolute() != directory / "main.py"
            or sys.modules.get(module.__name__) is not module):
        raise ValueError("未找到插件主模块")
    prepared = []
    for key in set(expected).union(patterns or {}):
        local = tuple(rule for rule in rules if rule in patterns[key]) if patterns and key in patterns else ()
        proxy_path = _Path(instance, directory, expected.get(key, []), local, files)
        child = sys.modules.get(f"{package}.{key[:-3]}")
        if (not isinstance(child, ModuleType) or not vars(child).get("__file__")
                or child.__name__ != f"{package}.{key[:-3]}"
                or Path(child.__file__).absolute() != directory / key
                or (vars(child).get("os") is not os and not isinstance(vars(child).get("os"), _LocalOS))):
            raise ValueError("插件图片模块来源不符")
        if child.os is os:
            prepared.append((child, _LocalOS(proxy_path)))
        elif vars(child.os.path) != vars(proxy_path):
            raise ValueError("插件图片适配范围已变化，请重新加载")
    for child, proxy in prepared:
        child.os = proxy
