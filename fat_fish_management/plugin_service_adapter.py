"""Guard a plugin's optional threaded ASGI service before its module executes.

The only transformations are fixed host code. A plan cannot supply Python,
method names, a port, a path or executable arguments.
"""
import ast
import hashlib
from importlib.machinery import PathFinder, SourceFileLoader
from pathlib import Path
import sys
from threading import RLock

from fat_fish_management.plugin_inventory import checksum, identifier


def _calls(scope, symbol):
    return [n for n in ast.walk(scope)
            if isinstance(n, ast.Call) and ast.unparse(n.func) == symbol]


def _matches(tree):
    """Require a private async cleanup routine called from a port-busy branch."""
    imports = {i.name for n in tree.body if isinstance(n, ast.Import)
               for i in n.names if i.asname is None}
    if not {"asyncio", "threading", "uvicorn"} <= imports:
        return
    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef):
            continue
        methods = {n.name: n for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        for start in methods.values():
            if not isinstance(start, ast.AsyncFunctionDef) or not start.args.args or start.args.args[0].arg != "self":
                continue
            threads = _calls(start, "threading.Thread")
            if len(threads) != 1:
                continue
            targets = [k.value for k in threads[0].keywords if k.arg == "target"]
            if len(targets) != 1 or not ast.unparse(targets[0]).startswith("self."):
                continue
            worker = methods.get(ast.unparse(targets[0])[5:])
            if (not isinstance(worker, ast.FunctionDef) or worker.decorator_list
                    or [arg.arg for arg in worker.args.args] != ["self"]):
                continue
            configs = _calls(worker, "uvicorn.Config")
            if len(configs) != 1:
                continue
            options = {k.arg: k for k in configs[0].keywords}
            if any(k not in options or ast.unparse(options[k].value) != "self." + k
                   for k in ("host", "port")):
                continue
            loops = _calls(worker, "asyncio.set_event_loop")
            if len(loops) != 1 or len(loops[0].args) != 1 or loops[0].keywords:
                continue
            loop = loops[0].args[0]
            if not isinstance(loop, ast.Name) or not any(
                    isinstance(n, ast.Assign) and ast.unparse(n) == f"{loop.id} = asyncio.new_event_loop()"
                    and n.lineno < loops[0].lineno for n in ast.walk(worker)):
                continue
            for branch in ast.walk(start):
                if (not isinstance(branch, ast.If) or branch.orelse or branch.lineno >= threads[0].lineno
                        or any(not isinstance(n, ast.Expr) or not isinstance(n.value, ast.Call)
                               or ast.unparse(n.value.func) not in {"logger.warning", "logger.info"}
                               for n in branch.body[:-1])
                        or not isinstance(branch.test, ast.UnaryOp) or not isinstance(branch.test.op, ast.Not)
                        or not isinstance(branch.test.operand, ast.Await)):
                    continue
                probe = branch.test.operand.value
                if not (isinstance(probe, ast.Call) and ast.unparse(probe.func).startswith("self.")
                        and [ast.unparse(a) for a in probe.args] == ["self.port"]):
                    continue
                call = branch.body[-1]
                if not isinstance(call, ast.Expr) or not isinstance(call.value, ast.Await):
                    continue
                call = call.value.value
                if not (isinstance(call, ast.Call) and ast.unparse(call.func).startswith("self._")
                        and [ast.unparse(a) for a in call.args] == ["self.port"]):
                    continue
                cleanup = methods.get(ast.unparse(call.func)[5:])
                if (not isinstance(cleanup, ast.AsyncFunctionDef) or cleanup.decorator_list
                        or len(cleanup.args.args) != 2 or cleanup in (start, worker)):
                    continue
                # Only calls inside the body we remove may be exempted.
                programs = [c for stmt in cleanup.body for c in _calls(stmt, "asyncio.create_subprocess_exec")
                            if c.args and isinstance(c.args[0], ast.Constant)
                            and c.args[0].value in ("taskkill", "taskkill.exe", "kill", "pkill")]
                if programs:
                    yield start, branch, cleanup, worker, options["host"], [*programs, *loops]


def detect(file, tree):
    """Use exact AST positions so unrelated calls on the same line stay blocked."""
    if not file.endswith(".py") or not all(k.isidentifier() for k in file[:-3].split("/")):
        return None
    matches = list(_matches(tree))
    if len(matches) == 1:
        return {"covered": sorted([n.lineno, n.col_offset] for n in matches[0][-1])}
    return None


def _transform(tree):
    (start, branch, cleanup, worker, host, _), = _matches(tree)
    # Keep the probe and suppress the whole cleanup path, including direct calls.
    branch.body = ast.parse(
        'import logging\nlogging.getLogger(__name__).warning("端口已占用，跳过独立面板启动")\nreturn'
    ).body
    cleanup.body = [ast.Return(value=None)]
    # Concurrent lifecycle callbacks can both pass the port probe before
    # either worker binds. Claim this instance before the first await.
    guard = ast.parse(
        'if getattr(self, "_ffa_service_starting", False):\n'
        '    return\n'
        'self._ffa_service_starting = True\n'
        'try:\n'
        '    self.host = "127.0.0.1"\n'
        'finally:\n'
        '    self._ffa_service_starting = False'
    ).body
    guard[-1].body.extend(start.body)
    start.body = guard
    host.value = ast.Constant(value="127.0.0.1")
    worker.body[:0] = ast.parse(
        'if threading.current_thread() is threading.main_thread():\n'
        '    raise RuntimeError("独立面板不能使用主线程")\n'
        'try:\n'
        '    asyncio.get_running_loop()\n'
        'except RuntimeError:\n'
        '    pass\n'
        'else:\n'
        '    raise RuntimeError("独立面板不能替换正在运行的事件循环")'
    ).body
    return ast.fix_missing_locations(tree)


class _Loader(SourceFileLoader):
    """Ignore cached bytecode and never persist transformed code."""
    def __init__(self, fullname, path, guard):
        super().__init__(fullname, str(path))
        self.guard = guard

    def get_code(self, fullname):
        if self.guard not in sys.meta_path:
            raise ImportError("插件已停用，无法启动独立面板")
        tree = self.guard.checked_tree(Path(self.path))
        return compile(_transform(tree), self.path, "exec", dont_inherit=True)


class _Guard:
    def __init__(self, directory, row):
        self.directory = directory
        self.rules = {}
        files = row["files"]
        if checksum(files) != row["sha256"] or not row.get("managed_services"):
            raise ValueError("插件服务适配收据无效")
        for key, plan in row["managed_services"].items():
            path = directory / key
            if (key not in files or not key.endswith(".py")
                    or not all(k.isidentifier() for k in key[:-3].split("/"))):
                raise ValueError("插件服务模块路径无效")
            self.rules[path] = (key, files[key], plan)
            self.checked_tree(path)

    def checked_tree(self, path):
        key, digest, plan = self.rules[path]
        if path.resolve() != path or path.is_symlink() or not path.is_file():
            raise ImportError("插件服务模块路径已改变")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ImportError("插件服务模块摘要已改变")
        tree = ast.parse(data, filename=str(path))
        if not plan or detect(key, tree) != plan:
            raise ImportError("插件服务适配依据不匹配")
        return tree

    def find_spec(self, fullname, path, target=None):
        if not any(fullname.rsplit(".", 1)[-1].casefold() == p.stem.casefold() for p in self.rules):
            return None
        spec = PathFinder.find_spec(fullname, path, target)
        if spec and spec.origin and Path(spec.origin).absolute() in self.rules:
            spec.loader = _Loader(fullname, Path(spec.origin).absolute(), self)
            return spec
        return None


_lock = RLock()


def deactivate(instance, name):
    directory = Path(instance).resolve() / "data/plugins" / name
    with _lock:
        for guard in tuple(sys.meta_path):
            if isinstance(guard, _Guard) and guard.directory == directory:
                sys.meta_path.remove(guard)


def prepare(instance, name, row):
    """Called after check_import verified the approval, package and dependencies."""
    with _lock:
        if row.get("adapter") != "service_guard":
            deactivate(instance, name)
            return
        if identifier(name) != row["name"]:
            raise ValueError("插件服务适配名称不匹配")
        directory = Path(instance).resolve() / "data/plugins" / name
        guard = _Guard(directory, row)
        for module in tuple(sys.modules.values()):
            origin = getattr(module, "__file__", None)
            if isinstance(origin, str) and Path(origin).absolute() in guard.rules:
                loader = getattr(module, "__loader__", None)
                if not isinstance(loader, _Loader) or loader.guard.rules != guard.rules:
                    raise ImportError("插件服务模块已加载，需重新启动后再安装")
        if any(isinstance(g, _Guard) and g.rules == guard.rules for g in sys.meta_path):
            return
        deactivate(instance, name)
        sys.meta_path.insert(0, guard)
