"""Distinguish platform-owned listeners from plugin-wide connection changes."""
import ast
from pathlib import Path

REGISTRIES = {"platform_registry", "platform_cls_map", "platform_insts", "platform_manager",
              "unregister_platform_adapters_by_module"}
LISTENERS = {"start_server", "serve", "bind", "listen"}
PLATFORM_OPERATIONS = REGISTRIES | LISTENERS


def member_name(node):
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.alias):
        return node.name
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _module(path):
    tree = ast.parse(path.read_bytes(), filename=str(path))
    # A module imported by AstrBot never runs its standalone CLI. Keep the else branch.
    cli = set()
    body = []
    for stmt in tree.body:
        if isinstance(stmt, ast.If) and ast.unparse(stmt.test) == "__name__ == '__main__'":
            cli.update(n.func.id for child in stmt.body for n in ast.walk(child)
                       if isinstance(n, ast.Call) and isinstance(n.func, ast.Name))
            body.extend(stmt.orelse)
        else:
            body.append(stmt)
    tree.body = body
    return tree, cli


def _methods(cls):
    for method in cls.body:
        if isinstance(method, ast.AsyncFunctionDef) and not method.decorator_list:
            yield method


def _body_nodes(fn):
    todo = list(fn.body)
    while todo:
        node = todo.pop()
        if isinstance(node, (ast.Lambda, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield node
        todo.extend(ast.iter_child_nodes(node))


def _owned_services(tree, file, method):
    """Resolve direct creation followed by an awaited call, without guessing receiver types."""
    imports = {a.name: Path(file).parent.joinpath(*s.module.split(".")).with_suffix(".py").as_posix()
               for s in tree.body if isinstance(s, ast.ImportFrom) and s.level == 1 and s.module
               for a in s.names if not a.asname}
    created = {}
    for stmt in method.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            receiver = ast.unparse(stmt.targets[0])
            created.pop(receiver, None)
            if isinstance(stmt.value, ast.Call) and isinstance(stmt.value.func, ast.Name):
                name = stmt.value.func.id
                created[receiver] = (imports.get(name, file), name, stmt.value.func)
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Await):
            call = stmt.value.value
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute):
                service = created.get(ast.unparse(call.func.value))
                if service:
                    yield (*service, call.func)


def native_listeners_only(directory, files, adapters):
    """Conservative static check for otherwise valid, disabled platform declarations."""
    # Reparse only the rare packages combining a declaration and listener. Bound
    # the retained tree size; larger packages stay on the confirmation path.
    if sum((directory / file).stat().st_size for file in files) > 1024 * 1024:
        return False
    trees, scripts = {}, {}
    for file in files:
        trees[file], scripts[file] = _module(directory / file)
    refs = {n for tree in trees.values() for n in ast.walk(tree)}
    # Ignore standalone entry points only when no importable code references them.
    used = {member_name(n) for n in refs}
    for file, cli in scripts.items():
        for fn in trees[file].body:
            if (isinstance(fn, ast.AsyncFunctionDef) and not fn.decorator_list
                    and fn.name in cli and fn.name not in used):
                for stmt in fn.body:
                    refs.difference_update(ast.walk(stmt))

    classes = {(file, cls.name): cls for file, tree in trees.items()
               for cls in tree.body if isinstance(cls, ast.ClassDef)}
    permitted = set()
    allowed_refs = set()
    protected_types = {name for _, name in adapters}
    protected_methods = {"run"}
    for file, name in adapters:
        cls = classes.get((file, name))
        if not cls:
            return False
        for method in _methods(cls):
            if method.name != "run":
                continue
            permitted.update(_body_nodes(method))
            for src, service, symbol, call in _owned_services(trees[file], file, method):
                target = classes.get((src, service))
                if not target:
                    continue
                for fn in _methods(target):
                    if fn.name == call.attr:
                        protected_types.add(service)
                        protected_methods.add(fn.name)
                        allowed_refs.update((symbol, call))
                        permitted.update(_body_nodes(fn))

    annotations = {n.annotation for n in refs if isinstance(n, ast.arg)}
    for n in refs:
        if isinstance(n, ast.alias) and n.name in protected_types and n.asname:
            return False
        member = member_name(n)
        if member in REGISTRIES:
            return False
        if member in LISTENERS and n not in permitted:
            return False
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "getattr":
            if len(n.args) > 1 and isinstance(n.args[1], ast.Constant) and n.args[1].value in protected_methods:
                return False
        if n not in allowed_refs and n not in annotations and isinstance(n, (ast.Name, ast.Attribute)):
            if member in protected_types or member in protected_methods:
                return False
    return True
