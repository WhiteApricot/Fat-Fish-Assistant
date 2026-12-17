"""Preflight uses package data only. Never import plugin code or install into the host."""
import ast
import importlib.metadata
import re
from pathlib import Path
from urllib.parse import urlsplit

from fat_fish_management import plugin_effects as effects
from fat_fish_management.plugin_inventory import checksum, fingerprint, identifier
from fat_fish_management.plugin_platform_lifecycle import PLATFORM_OPERATIONS, member_name, native_listeners_only

HOST = "4.29.3"
RISK = {"exec", "eval", "system", "Popen", "create_subprocess_shell", "run_until_complete",
        "set_event_loop", "send_group_msg", "send_private_msg", "call_action", "send_message",
        "send_msg", "add_job", "create_task", "set_provider", "register_platform_adapter"}
REGISTRIES = {"star_registry", "star_map", "star_handlers_registry", "sys.modules", "llm_tools"}


def _module_slot(target):
    """Return the exact sys.modules slot, including lazy module class changes."""
    if isinstance(target, ast.Attribute) and target.attr == "__class__":
        target = target.value
    if (isinstance(target, ast.Subscript) and isinstance(target.value, ast.Attribute)
            and target.value.attr == "modules" and isinstance(target.value.value, ast.Name)
            and target.value.value.id == "sys"):
        return target.slice
    return None


class InvalidMetadata(ValueError):
    public_message = ("肥鱼助手已阻止安装：插件元数据中的名称无效或与受保护组件重名。"
                      "请联系作者修正 metadata.yaml 的 name 后重试，无需前往 DeepSeek Harness 审核。")

    def __init__(self):
        super().__init__(self.public_message)


class BlockedOperation(ValueError):
    """Expose only an unambiguous package-relative source location and a policy label."""

    def __init__(self, file, line, *, operation=None, registry_write=False):
        if registry_write:
            reason = "写入宿主注册表"
        elif operation is None:
            reason = "访问宿主控制台并含写入操作，不能修改随包界面"
        elif operation == "platform_declaration":
            reason = "无法确认此插件只声明未启用的新平台，可能直接启动服务或修改现有连接"
        elif operation == "process_control":
            reason = "检测到结束系统进程的调用，可能导致其他应用退出"
        elif operation == "direct_delivery":
            reason = "插件直接向 QQ 指定会话发送消息，可能绕过肥鱼助手的收件人检查。请改用支持会话授权的版本"
        elif operation == "set_event_loop":
            reason = "调用了 set_event_loop，需要核对它运行的线程及对事件循环的影响"
        elif operation in RISK:
            reason = f"{operation} 涉及后台、外发或宿主状态"
        else:
            reason = "调用宿主注册表的非只读接口"
        # Package paths and arbitrary call expressions are controlled by the archive.
        location = "插件源码"
        if (len(file) <= 120 and all(re.fullmatch(r"[A-Za-z0-9_\-\u4e00-\u9fff][A-Za-z0-9_.\-\u4e00-\u9fff]*", part)
                                    for part in file.split("/"))):
            location = file
        self.public_message = f"肥鱼助手已阻止安装：{location}:{line} {reason}。不能通过 DeepSeek Harness 批准，请在隔离环境复核。"
        super().__init__(self.public_message)


def _registry_fallbacks(tree):
    """Only a failed import's own name can be rebound without touching the host."""
    for block in ast.walk(tree):
        if not isinstance(block, ast.Try):
            continue
        if not any(isinstance(stmt, ast.ImportFrom) and not stmt.level
                   and stmt.module == "astrbot.core.star.star_handler"
                   and any(item.name == "star_handlers_registry" and not item.asname
                           for item in stmt.names) for stmt in block.body):
            continue
        for handler in block.handlers:
            if not isinstance(handler.type, ast.Name) or handler.type.id != "ImportError":
                continue
            for stmt in handler.body:
                if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                        and isinstance(stmt.targets[0], ast.Name)
                        and stmt.targets[0].id == "star_handlers_registry"
                        and isinstance(stmt.value, ast.Constant) and stmt.value.value is None):
                    yield stmt


def _dashboard_writes(tree):
    """Flag possible dashboard changes without skipping the rest of preflight."""
    accessors = {"resolve_dashboard_dist", "get_bundled_dashboard_dist_path"}
    uses_dashboard = any(
        isinstance(n, ast.alias) and n.name in accessors
        or isinstance(n, ast.Attribute) and n.attr in accessors
        for n in ast.walk(tree)
    )
    if not uses_dashboard:
        return
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call):
            continue
        op = ast.unparse(n.func).split(".")[-1]
        if op in {"write_text", "write_bytes", "unlink", "rmtree", "move", "rename"}:
            yield n.lineno


def _local_tool_lists(tree):
    """A function-local list literal does not mutate the host tool registry."""
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    for node in parents:
        if not (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "llm_tools"
                and isinstance(node.value, ast.List)):
            continue
        scope = parents[node]
        while not isinstance(scope, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            scope = parents[scope]
        if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)) and not any(
                isinstance(stmt, (ast.Global, ast.Nonlocal)) and "llm_tools" in stmt.names
                for stmt in ast.walk(scope)):
            yield node
            # Only the same function's local list with a single binding.
            if sum(isinstance(n, ast.Name) and n.id == "llm_tools" and isinstance(n.ctx, ast.Store)
                   for n in ast.walk(scope)) != 1 or any(
                    isinstance(n, ast.ClassDef)
                    or (isinstance(n, ast.arg) and n.arg == "llm_tools")
                    or (isinstance(n, ast.alias) and (n.asname or n.name.split(".")[0]) in {"*", "llm_tools"})
                    or (n is not scope and isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)))
                    for n in ast.walk(scope)):
                continue
            for call in ast.walk(scope):
                if (isinstance(call, ast.Call) and ast.unparse(call.func) == "llm_tools.append"
                        and call.lineno > node.end_lineno):
                    yield call


def _lifecycle_tasks(tree):
    """Recognize a single stored task with a matching unconditional cleanup path.

    Only the create_task call is accounted for here. Scan the coroutine and
    all other calls as usual, including new tasks spawned by the coroutine.
    """
    def methods(cls, name):
        return [n for n in cls.body if isinstance(n, (ast.AsyncFunctionDef, ast.FunctionDef))
                and n.name == name]

    def cancels(stmt, field):
        if isinstance(stmt, ast.If) and ast.unparse(stmt.test) == field and stmt.body:
            stmt = stmt.body[0]
        return (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call)
                and ast.unparse(stmt.value) == field + ".cancel()")

    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef):
            continue
        init, stop = methods(cls, "initialize"), methods(cls, "terminate")
        if any(len(m) != 1 or not isinstance(m[0], ast.AsyncFunctionDef)
               or m[0].decorator_list for m in (init, stop)):
            continue
        body = stop[0].body
        if ast.get_docstring(stop[0]) is not None:
            body = body[1:]
        if not body:
            continue
        for stmt in init[0].body:
            if not (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                    and isinstance(stmt.targets[0], ast.Attribute)
                    and ast.unparse(stmt.targets[0].value) == "self"):
                continue
            field = ast.unparse(stmt.targets[0])
            call = stmt.value
            if not (isinstance(call, ast.Call) and ast.unparse(call.func) == "asyncio.create_task"
                    and len(call.args) == 1 and not call.keywords and cancels(body[0], field)):
                continue
            coro = call.args[0]
            if not (isinstance(coro, ast.Call) and isinstance(coro.func, ast.Attribute)
                    and ast.unparse(coro.func.value) == "self" and not coro.args and not coro.keywords):
                continue
            target = methods(cls, coro.func.attr)
            if len(target) != 1 or not isinstance(target[0], ast.AsyncFunctionDef) or target[0].decorator_list:
                continue
            if any(isinstance(node, ast.Attribute) and not isinstance(node.ctx, ast.Load)
                   and node is not stmt.targets[0] and ast.unparse(node) == field
                   for member in cls.body for node in ast.walk(member)
                   if not (isinstance(member, ast.FunctionDef) and member.name == "__init__")):
                continue
            yield call


def _joined_tasks(tree):
    """An immediately awaited call cannot outlive the handler as detached work."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Await) and isinstance(node.value, ast.Call):
            call = node.value
            if ast.unparse(call.func) in {"asyncio.create_task", "loop.create_task"} and call.args:
                yield call


def _session_switches(tree):
    """Recognize the native provider API only for the handler's current session."""
    from collections import Counter

    for fn in ast.walk(tree):
        if not isinstance(fn, ast.AsyncFunctionDef) or not fn.decorator_list:
            continue
        args = fn.args.posonlyargs + fn.args.args
        if len(args) < 2:
            continue
        sender = args[1].arg
        origin = sender + ".unified_msg_origin"
        assignments = Counter(n.id for n in ast.walk(fn)
                              if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)))
        if assignments[sender]:
            continue
        refs = {origin}
        for stmt in fn.body:
            if (isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                    and isinstance(stmt.targets[0], ast.Name) and ast.unparse(stmt.value) == origin):
                name = stmt.targets[0].id
                if assignments[name] == 1:
                    refs.add(name)
            stack = [stmt]
            while stack:
                node = stack.pop()
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                    continue
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "set_provider"
                        and ast.unparse(node.func) == "self.context.provider_manager.set_provider"
                        and len(node.args) == 2 and not any(isinstance(a, ast.Starred) for a in node.args)
                        and len(node.keywords) == 1 and node.keywords[0].arg == "umo"
                        and ast.unparse(node.keywords[0].value) in refs):
                    yield node
                stack.extend(ast.iter_child_nodes(node))


def _native_senders(tree):
    """Recognize direct imports of AstrBot's Context forwarding API, including aliases."""
    candidates = {item.asname or item.name for node in tree.body
                  if isinstance(node, ast.ImportFrom) and not node.level and node.module == "astrbot.api.star"
                  for item in node.names if item.name == "StarTools"}
    if not candidates:
        return set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for item in node.names:
                if item.name == "*":
                    return set()
                if not (isinstance(node, ast.ImportFrom) and not node.level
                        and node.module == "astrbot.api.star" and item.name == "StarTools"):
                    candidates.discard(item.asname or item.name.split(".")[0])
        elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            candidates.discard(node.id)
        elif isinstance(node, ast.arg):
            candidates.discard(node.arg)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler)):
            candidates.discard(node.name)
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store) and node.attr == "send_message":
            candidates.discard(ast.unparse(node.value))
    return {name + ".send_message" for name in candidates}


def _local_method(directory, files, file, tree, symbol):
    """Distinguish relative plugin helpers from host calls. Still require review."""
    target, _, method = symbol.rpartition(".")
    if method not in {"set_provider", "send_message"}:
        return False
    nodes = list(ast.walk(tree))
    if target.startswith("self.") and method == "set_provider":
        constructors = [n.value.func.id for n in nodes if isinstance(n, ast.Assign)
                        and any(ast.unparse(t) == target for t in n.targets)
                        and isinstance(n.value, ast.Call) and isinstance(n.value.func, ast.Name)]
        if len(constructors) != 1:
            return False
        binding = constructors[0]
    elif target.isidentifier() and method == "send_message":
        binding = target
    else:
        return False
    for node in nodes:
        if (isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and node.id == binding
                or isinstance(node, ast.arg) and node.arg == binding):
            return False
    imports = [(n, item) for n in nodes if isinstance(n, (ast.ImportFrom, ast.Import))
               for item in n.names if (item.asname or item.name) == binding]
    if not imports or any(not isinstance(n, ast.ImportFrom) or not n.level for n, _ in imports):
        return False
    candidates = set()
    for n, item in imports:
        parts = Path(file).parts
        if n.level > len(parts):
            return False
        module = (n.module or "").split(".") if n.module else []
        if method == "send_message":
            module.append(item.name)
        if not module:
            return False
        path = Path(*parts[:-n.level], *module).with_suffix(".py")
        candidates.add((path.as_posix(), item.name))
    if len(candidates) != 1:
        return False
    path, name = candidates.pop()
    if path not in files or "tests" in Path(path).parts:
        return False
    body = ast.parse((directory / path).read_bytes()).body
    if method == "set_provider":
        classes = [c for c in body if isinstance(c, ast.ClassDef) and c.name == name]
        if len(classes) != 1:
            return False
        body = classes[0].body
    return any(isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and f.name == method for f in body)


def source_key(value):
    if not value:
        return "upload"
    url = urlsplit(value)
    if url.scheme != "https" or not url.hostname or url.username or url.password:
        raise ValueError("请使用无凭据的 HTTPS 仓库或上传本地包")
    return "https://" + url.netloc.lower() + url.path.removesuffix("/").removesuffix(".git")


def dependencies(path, wheelhouse=None, *, download=False):
    from fat_fish_management.plugin_wheels import resolve
    if not path.exists():
        return {}, {}
    lines = []
    testing = False
    test_label = False
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        if raw.strip().casefold().startswith(("# 测试框架", "# test framework")):
            test_label = True
            continue
        if raw.strip().casefold() in {"# 测试依赖", "# test dependencies"}:
            testing = True
        elif raw.strip().casefold() in {"# 运行依赖", "# runtime dependencies"}:
            testing = False
        elif not testing:
            line = raw.split("#", 1)[0].strip()
            if line:
                if not (test_label and re.match(r"^pytest(?:-asyncio)?(?:[<>=!~; ]|$)", line, re.I)):
                    lines.append(line)
                test_label = False
    try:
        return resolve(lines, wheelhouse, download=download)
    except ValueError as exc:
        raise ValueError(f"requirements.txt 依赖检查失败，未修改宿主环境。{exc}") from exc


def verify_dependencies(row):
    for key, version in row["dependencies"].items():
        if key in row.get("wheels", {}):
            continue
        current = HOST if key == "astrbot" else importlib.metadata.version(key)
        if current != version:
            raise ValueError(f"{key} 依赖版本已变更，请重新安装")


class NativeConflict(ValueError):
    public_message = ("肥鱼助手暂停安装：重名的指令或别名格式较复杂，无法自动添加数字后缀。"
                      "请先在 AstrBot 指令管理中调整重名的指令或别名，再重新安装。")

    def __init__(self, reason=None):
        if reason:
            self.public_message = "肥鱼助手已阻止安装：" + reason + "。"
        super().__init__(self.public_message)


class CommandSnapshot(dict):
    """Native filters are captured on the event loop, before preflight runs off-thread."""
    def __init__(self, managed=()):
        super().__init__()
        self.managed = set(managed)
        self.renamed = set()
        self.nested = set()

    def record_child(self, owner, original, parents):
        # Receipts from older cores also listed subcommands as top-level names.
        self.nested.add((owner, original))
        self.setdefault(owner, set()).update(p.split()[0] for p in parents if p.strip())

    def record(self, owner, original, current):
        self.setdefault(owner, set()).update(current)
        if original and current and original not in current:
            self.renamed.add((owner, original))


def _roots(owner, row, snapshot):
    if not isinstance(snapshot, CommandSnapshot):
        return row["commands"]
    return {cmd for cmd in row["commands"]
            if (owner, cmd) not in snapshot.nested or cmd in snapshot.get(owner, ())}


def _command_plan(name, commands, installed, snapshot, occupied):
    # An unverified absence (e.g. a disabled plugin) cannot prove a native rename.
    native = set()
    stale = set()
    live = isinstance(snapshot, CommandSnapshot)
    if live:
        for owner, names in snapshot.items():
            if owner != name:
                native.update(names)
    for other, row in installed.items():
        if other == name:
            continue
        for cmd in commands.intersection(_roots(other, row, snapshot)):
            if live and (other, cmd) in snapshot.renamed:
                stale.add(cmd)
            else:
                native.add(cmd)
    # An installed entry always keeps its name. Only new top-level filters
    # are changed, including their aliases, never the existing owner's filter.
    managed = snapshot.managed if live else set()
    taken = native | managed
    aliases = _numbered_aliases(commands, commands & taken, occupied | taken)
    return aliases, ("command_conflict" if aliases else "stale_receipt" if stale else "")


def _numbered_aliases(commands, collisions, occupied):
    used = {value.casefold() for value in (*commands, *occupied)}
    mapping = {}
    for command in sorted(collisions):
        if not command.isidentifier():
            raise NativeConflict()
        index = 1
        while (command + str(index)).casefold() in used:
            index += 1
        mapping[command] = command + str(index)
        used.add(mapping[command].casefold())
    return mapping


def _platform_declarations(tree, file, *, dependency=False):
    """Only recognize top-level, inactive declarations using the native decorator."""
    decorator = "register_platform_adapter"
    imports = [(n, a) for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
               for a in n.names if a.name == decorator]
    if not imports:
        return {}
    nodes = list(ast.walk(tree))

    def reject(node):
        raise BlockedOperation(file, node.lineno, operation="platform_declaration")

    origin, symbol = imports[0]
    if (dependency or len(imports) != 1 or origin not in tree.body or origin.level
            or origin.module not in {"astrbot.api.platform", "astrbot.core.platform.register"}):
        reject(origin)
    alias = symbol.asname or decorator
    bases = [(n, a) for n in tree.body if isinstance(n, ast.ImportFrom) and not n.level
             and n.module in {"astrbot.api.platform", "astrbot.core.platform"}
             for a in n.names if a.name == "Platform"]
    if len(bases) != 1:
        reject(origin)
    base_import, base_symbol = bases[0]
    base = base_symbol.asname or "Platform"
    protected = {alias, base}
    out = {}
    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef):
            continue
        for call in cls.decorator_list:
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == alias):
                continue
            if (min(cls.lineno, call.lineno) <= max(origin.lineno, base_import.lineno)
                    or len(cls.decorator_list) != 1 or len(cls.bases) != 1 or cls.keywords
                    or not isinstance(cls.bases[0], ast.Name) or cls.bases[0].id != base
                    or any(k.arg is None for k in call.keywords)):
                reject(call)
            try:
                args = [ast.literal_eval(a) for a in call.args]
                kwargs = {k.arg: ast.literal_eval(k.value) for k in call.keywords}
            except (ValueError, TypeError, RecursionError):
                reject(call)
            name = args[0] if args else kwargs.get("adapter_name")
            cfg = args[2] if len(args) >= 3 else kwargs.get("default_config_tmpl")
            if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", name)
                    or (args and "adapter_name" in kwargs) or (len(args) >= 3 and "default_config_tmpl" in kwargs)
                    or (cfg is not None and (not isinstance(cfg, dict) or cfg.get("enable", False) is not False
                        or any(cfg.get(k, name) != name for k in ("id", "type"))))):
                reject(call)
            out[call] = (name, cls.name)
    uses = {call.func for call in out}
    if not out or alias == base:
        reject(origin)
    for n in nodes:
        if isinstance(n, ast.alias) and n not in {symbol, base_symbol}:
            if n.name == "*" or (n.asname or n.name.split(".")[0]) in protected:
                reject(n)
        if isinstance(n, ast.Name) and ((n.id == alias and n not in uses)
                or (n.id == base and not isinstance(n.ctx, ast.Load))):
            reject(n)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler)) and n.name in protected:
            reject(n)
    return out


def _check_platform_names(name, declarations, occupied, plugins, installed):
    if not declarations:
        # Unloading a shorter directory prefix would deregister an existing adapter.
        if any(other != name and other.casefold().startswith(name.casefold())
               and row.get("platform_adapters") for other, row in installed.items()):
            raise NativeConflict("插件目录前缀重叠，停用时可能误移除平台")
        return

    def valid(values):
        return isinstance(values, (set, frozenset, list, tuple)) and all(
            isinstance(v, str) and v.strip() for v in values)

    if not valid(occupied) or not valid(plugins):
        raise NativeConflict("无法确认平台配置和已安装插件，请在运行中的实例复核")
    reserved = {x.casefold() for x in occupied}
    for row in installed.values():
        reserved.update(x.casefold() for x in row.get("platform_adapters", ()))
    names = {v.casefold() for v in declarations}
    if len(names) != len(declarations) or names & reserved:
        raise NativeConflict("新平台名称与现有配置或已注册平台重名")
    # AstrBot 4.29.3 unregisters adapters by module prefix on unload.
    for other in set(plugins).union(installed):
        if other != name and (name.casefold().startswith(other.casefold())
                              or other.casefold().startswith(name.casefold())):
            raise NativeConflict("插件目录前缀重叠，停用时可能误移除平台")


def inspect_package(directory, source="", installed=None, *, wheelhouse=None, download=False,
                    reserved=(), platform_names=None, plugin_names=None, market_review=False):
    import yaml
    from packaging.specifiers import SpecifierSet
    files = fingerprint(directory, staged=True)
    metadata = [directory / file for file in ("metadata.yaml", "metadata.yml") if file in files]
    if len(metadata) != 1:
        raise ValueError("请提供唯一的 metadata.yaml 或 metadata.yml")
    meta = yaml.safe_load(metadata[0].read_text(encoding="utf-8-sig"))
    if not isinstance(meta, dict) or not str(meta.get("version") or "").strip():
        raise ValueError("缺少插件元数据或版本")
    try:
        name = identifier(meta.get("name"))
    except ValueError as exc:
        raise InvalidMetadata() from exc
    if HOST not in SpecifierSet(str(meta.get("astrbot_version") or "")):
        raise ValueError(f"metadata.yaml 需要不同的 AstrBot 版本，当前为 {HOST}")
    from fat_fish_management.plugin_wheels import DIRECTORY, NATIVE_SUFFIXES, stage
    if (directory / DIRECTORY).exists():
        raise ValueError("插件包含保留的依赖目录")
    input_digest = checksum(files)
    data_bindings = {}
    lock, selected = dependencies(directory / "requirements.txt", wheelhouse, download=download)
    owned = (installed or {}).get(name, {}).get("modules", [])
    verified_files = set()
    wheels, modules = stage(directory, selected, owned, verified_files=verified_files)
    if wheels:
        files = fingerprint(directory, staged=True, managed_wheels=True)
    commands, routes, tools = set(), set(), set()
    review = []
    native = next((file for file in sorted(files) if Path(file).suffix.lower() in NATIVE_SUFFIXES), None)
    if native:
        review.append({"file": native, "line": 0, "capability": "native_dependency"})
    # Updating a plugin must not force its own alias to move to the next number.
    occupied = ({cmd for owner, names in reserved.items() if owner != name for cmd in names}
                if isinstance(reserved, dict) else set(reserved))
    from fat_fish_management.plugin_features import Signals
    signals = Signals()
    if "_conf_schema.json" in files:
        signals.schema((directory / "_conf_schema.json").read_bytes())
    services = {}
    standalone = set()
    declared_aliases = set()
    adapters = []
    active_platform = None
    platform_modules = set()
    adapter_locations = set()
    platform_classes = set()
    constructors = set()
    for file in sorted(files):
        if Path(file).suffix != ".py" or "tests" in Path(file).parts or Path(file).name.startswith("test_"):
            continue
        tree = ast.parse((directory / file).read_bytes(), filename=file)
        if not set(Path(file).parts) & {DIRECTORY, "test", ".venv", "venv"}:
            signals.observe(tree)
        if file == "main.py":
            from fat_fish_management.plugin_data_plan import bindings
            data_bindings = bindings(tree, files)
        groups = {fn.name for fn in ast.walk(tree) if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
                  for decorator in fn.decorator_list if isinstance(decorator, ast.Call)
                  and ast.unparse(decorator.func).split(".")[-1] in {"command_group", "group"}}
        fallbacks = set(_registry_fallbacks(tree)) | set(_local_tool_lists(tree))
        for line in _dashboard_writes(tree):
            if not market_review:
                raise BlockedOperation(file, line)
            review.append({"file": file, "line": line, "capability": "dashboard_write"})
        covered = set()
        if file not in verified_files:
            from fat_fish_management.plugin_service_adapter import detect as detect_service
            service = detect_service(file, tree)
            if service:
                services[file] = service
                covered = {tuple(pair) for pair in service["covered"]}
        # Prefer the actionable process-control finding over incidental event loop setup.
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call) or not call.args:
                continue
            if ast.unparse(call.func).rsplit(".", 1)[-1] not in {
                    "create_subprocess_exec", "Popen", "run", "call", "check_call", "check_output"}:
                continue
            program = call.args[0]
            if isinstance(program, (ast.List, ast.Tuple)) and program.elts:
                program = program.elts[0]
            if (isinstance(program, ast.Constant) and isinstance(program.value, str)
                    and re.split(r"[\\/]", program.value)[-1].lower() in {"taskkill", "taskkill.exe", "kill", "pkill"}):
                if (call.lineno, call.col_offset) not in covered:
                    if not market_review:
                        raise BlockedOperation(file, call.lineno, operation="process_control")
                    review.append({"file": file, "line": call.lineno, "capability": "process_control"})
        interactive = market_review and file not in verified_files
        if interactive:
            if file == "main.py":
                from fat_fish_management.plugin_conflict_probe import chat_findings
                review.extend(chat_findings(tree))
            direct = set(effects.host_writes(tree))
            lines = {line for line, _ in direct}
            direct.update((line, key) for line, key in effects.conditional_writes(tree) if line not in lines)
            review.extend({"file": file, "line": line, "capability": capability}
                          for line, capability in sorted(direct))
        native_senders = _native_senders(tree)
        declarations = _platform_declarations(tree, file, dependency=file in verified_files)
        if file not in verified_files:
            platform_modules.add(file)
        switches = set(_session_switches(tree)) if any(
            isinstance(n, ast.Attribute) and n.attr == "set_provider" for n in ast.walk(tree)) else set()
        joined = set(_joined_tasks(tree)) | set(_lifecycle_tasks(tree))
        for node in ast.walk(tree):
            if file not in verified_files and member_name(node) in PLATFORM_OPERATIONS:
                active_platform = (file, node.lineno)
            if isinstance(node, ast.Call):
                symbol = ast.unparse(node.func)
                key = symbol.split(".")[-1]
                if file not in verified_files:
                    constructors.add(key)
                if node in declarations:
                    adapter_name, cls_name = declarations[node]
                    platform_classes.add(cls_name)
                    adapter_locations.add((file, cls_name))
                    adapters.append(adapter_name)
                    review.append({"file": file, "line": node.lineno, "capability": "platform_adapter"})
                    continue
                if (file not in verified_files and key in {"create_persona", "update_persona", "delete_persona"}
                        and "persona_manager" in symbol.split(".")[:-1]):
                    review.append({"file": file, "line": node.lineno, "capability": "persona_write"})
                if node in switches and file not in verified_files:
                    review.append({"file": file, "line": node.lineno, "capability": "session_provider"})
                    continue
                action = None
                if key == "call_action" and node.args and isinstance(node.args[0], ast.Constant):
                    action = node.args[0].value
                if interactive:
                    if key == "call_action" and not node.args:
                        arg = next((k.value for k in node.keywords if k.arg == "action"), None)
                        if isinstance(arg, ast.Constant):
                            action = arg.value
                    operation = action if key == "call_action" else key
                    effect = effects.ACTIONS.get(operation)
                    if operation in ("get_login_info", "get_group_list", "get_stranger_info"):
                        effect = operation
                    if (key == "eval" and isinstance(node.func, ast.Attribute)
                            and isinstance(node.func.value, ast.Name)
                            and node.func.value.id not in {"builtins", "__builtins__"}
                            and any(isinstance(arg, ast.Lambda) for arg in node.args)):
                        effect = "method_eval"
                    if operation in effects.SEND:
                        effect = "platform_send"
                    if effect:
                        review.append({"file": file, "line": node.lineno, "capability": effect})
                        continue
                if action in ("send_group_msg", "send_private_msg", "send_msg"):
                    raise BlockedOperation(file, node.lineno, operation="direct_delivery")
                if key in ("set_group_card", "set_qq_profile") or action in ("set_group_card", "set_qq_profile"):
                    review.append({"file": file, "line": node.lineno, "capability": action or key})
                    continue
                if key == "set_event_loop" and (node.lineno, node.col_offset) in covered:
                    continue
                if node in joined or node in fallbacks or (symbol == "platform.system" and not node.args and not node.keywords):
                    continue
                if (file not in verified_files and key in {"send_message", "set_provider"}
                        and _local_method(directory, files, file, tree, symbol)):
                    review.append({"file": file, "line": node.lineno, "capability": "local_" + key})
                    continue
                if (symbol in native_senders
                        or symbol.endswith((".context.send_message", "._context.send_message", ".context.add_llm_tools"))
                        or symbol in {"context.send_message",
                               "asyncio.create_task", "loop.create_task", "asyncio.get_running_loop().create_task",
                               "star_handlers_registry.get_handlers_by_event_type"}
                        or key == "add_job" or action in ("get_group_msg_history", "get_group_member_info", "get_group_info",
                                                        "get_group_member_list", "get_msg", "get_forward_msg", "send_poke")):
                    review.append({"file": file, "line": node.lineno, "capability": action or key})
                    continue
                if file in verified_files and symbol == "sys.modules.copy" and not node.args and not node.keywords:
                    continue
                registry_call = key not in {"get", "items", "keys", "values"} and any(
                    symbol.startswith(reg + ".") for reg in REGISTRIES)
                if (file in verified_files and key in RISK and not registry_call
                        and key not in {"set_provider", "register_platform_adapter", "set_event_loop"}):
                    review.append({"file": file, "line": node.lineno, "capability": "dependency_" + key})
                    continue
                if interactive and not registry_call:
                    effect = {
                        "call_action": "unknown_platform", "send_message": "platform_send",
                        "set_provider": "change_model", "set_event_loop": "host_loop",
                        "run_until_complete": "host_loop", "create_task": "create_task",
                        "eval": "host_execution", "exec": "host_execution", "system": "host_execution",
                        "Popen": "host_execution", "create_subprocess_shell": "host_execution",
                    }.get(key)
                    if effect:
                        review.append({"file": file, "line": node.lineno, "capability": effect})
                        continue
                if registry_call and (interactive or (
                        market_review and file in verified_files
                        and symbol in {"sys.modules.pop", "sys.modules.setdefault"})):
                    review.append({"file": file, "line": node.lineno, "capability": "registry_change"})
                    continue
                if key in RISK or registry_call:
                    raise BlockedOperation(file, node.lineno, operation=key)
                if key == "llm_tool" and not file.startswith(DIRECTORY + "/"):
                    arg = next((kw.value for kw in node.keywords if kw.arg == "name"),
                               node.args[0] if node.args else None)
                    if (isinstance(arg, ast.Constant) and isinstance(arg.value, str)
                            and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", arg.value)
                            and not arg.value.startswith("ffa_")):
                        tools.add(arg.value)
                if file not in verified_files and key in ("command", "command_group"):
                    if isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name) and node.func.value.id in groups:
                        continue
                    options = {kw.arg: kw.value for kw in node.keywords}
                    standalone_filter = symbol == key or symbol.endswith("filter." + key)
                    arg = node.args[0] if node.args else options.get("command_name" if key == "command" else "command_group_name")
                    if arg is None and key == "command_group":
                        arg = options.get("group_name")
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        commands.add(arg.value)
                        if standalone_filter:
                            standalone.add(arg.value)
                    alias = node.args[2] if len(node.args) > 2 else options.get("alias")
                    if isinstance(alias, (ast.List, ast.Set, ast.Tuple)):
                        values = {x.value for x in alias.elts
                                  if isinstance(x, ast.Constant) and isinstance(x.value, str)}
                        occupied.update(values)
                        if standalone_filter:
                            declared_aliases.update(values)
                        elif key == "command_group":
                            commands.update(values)
                if key in {"register_web_api", "register_plugin_page_api"} and node.args:
                    arg = node.args[0]
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        routes.add(arg.value)
            elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                if node in fallbacks:
                    continue
                for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                    slot = _module_slot(target) if file in verified_files else None
                    if slot is not None and isinstance(node, ast.Assign):
                        if isinstance(slot, ast.Name) and slot.id == "__name__":
                            continue
                        if market_review:
                            review.append({"file": file, "line": node.lineno, "capability": "registry_change"})
                            continue
                    if interactive and isinstance(target, ast.Attribute) and target.attr in {"call_action", "send_message"}:
                        review.append({"file": file, "line": node.lineno, "capability": "platform_hook"})
                    if any((isinstance(part, ast.Name) and part.id in REGISTRIES)
                           or (isinstance(part, ast.Attribute) and
                               (part.attr in REGISTRIES or ast.unparse(part) in REGISTRIES))
                           for part in ast.walk(target)):
                        if not interactive:
                            raise BlockedOperation(file, node.lineno, registry_write=True)
                        review.append({"file": file, "line": node.lineno, "capability": "registry_change"})
    for other, row in (installed or {}).items():
        if other == name:
            continue
        if set(modules).intersection(row.get("modules", [])):
            raise ValueError(f"与 {other} 的独立模块重名")
        if other.casefold() == name.casefold() or routes.intersection(row["routes"]):
            raise ValueError(f"与 {other} 的标识或路由冲突，请保留一个版本")
        occupied.update(_roots(other, row, reserved))
    if market_review and active_platform and adapters:
        if native_listeners_only(directory, platform_modules, adapter_locations):
            active_platform = None
    if constructors.intersection(platform_classes) or (active_platform and adapters):
        if not market_review:
            if constructors.intersection(platform_classes):
                raise NativeConflict("插件主动创建平台连接，需要独立核验")
            raise BlockedOperation(*active_platform, operation="platform_declaration")
        # Preserve identity and collision checks. Do not advertise inactive
        # adapters when the package can start one outside dashboard settings.
        for item in review:
            if item["capability"] == "platform_adapter":
                item["capability"] = "platform_control"
    _check_platform_names(name, adapters, platform_names, plugin_names, installed or {})
    commands.update(declared_aliases)
    aliases, adjustment = _command_plan(name, standalone | declared_aliases,
                                         installed or {}, reserved, occupied | commands)
    if adjustment == "stale_receipt":
        review.append({"file": "", "line": 0, "capability": "respect_native_name"})
    commands = {aliases.get(command, command) for command in commands}
    from fat_fish_management.plugin_storage_adapter import detect
    patterns = {}
    outputs = detect(directory, files, patterns=patterns)
    if services:
        if outputs or patterns:
            raise ValueError("独立面板和图片目录需要同时调整，请先核验组合方案")
        adjustment = "managed_service"
        for path in services:
            review.append({"file": path, "line": 0, "capability": "service_guard"})
    if outputs or patterns:
        if adjustment and adjustment not in {"command_conflict", "stale_receipt"}:
            raise ValueError("需要同时调整多项行为，请先在独立环境验证")
        adjustment = "managed_storage"
        review.append({"file": "", "line": 0, "capability": "data_directory"})
    if data_bindings:
        if services:
            raise NativeConflict("数据文件与独立面板需要组合验证，请先在隔离环境中核对")
        adjustment = "source_data"
        review.append({"file": "main.py", "line": 0, "capability": "data_bindings"})
    return {**({"platform_adapters": sorted(adapters)} if adapters else {}),
            **({"data_bindings": data_bindings, "input_digest": input_digest} if data_bindings else {}),
            **({"adjustment": adjustment} if adjustment else {}),
            **({"managed_services": services, "adapter": "service_guard"} if services else {}),
            **({"managed_storage": outputs or {}, "adapter": "data_directory"} if outputs or patterns else {}),
            **({"pending_patterns": patterns} if patterns else {}),
            "features": signals.result(), "dynamic_tools": "add_llm_tools" in signals.calls,
            "tools": sorted(tools), "review": review, "aliases": aliases, "name": name, "version": str(meta["version"]), "host": HOST, "source": source_key(source),
            "files": files, "sha256": checksum(files), "dependencies": lock, "commands": sorted(commands),
            "wheels": wheels, "modules": modules, "routes": sorted(routes), "trial": "not_run"}
