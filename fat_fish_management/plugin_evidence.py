"""Collect bounded, anonymous evidence for review prose, never for authorization."""
import ast
from pathlib import Path

from fat_fish_management.plugin_inventory import checksum, fingerprint, inventory


def module_evidence(instance, proposal, package=None):
    from fat_fish_management.plugin_resume import _cache
    try:
        if package is None:
            package, _ = _cache(instance, proposal)
        files = fingerprint(package, staged=True)
        if checksum(files) != proposal["sha256"]:
            return None
        main = Path(package) / "main.py"
        if main.stat().st_size > 1024 * 1024:
            return None
        tree = ast.parse(main.read_bytes())
        lines = {item.get("line") for item in proposal["review"]
                 if item.get("file") == "main.py" and item["capability"] == "registry_change"}
        writes = [node for node in ast.walk(tree) if isinstance(node, ast.Subscript)
                  and isinstance(node.ctx, ast.Store) and node.lineno in lines
                  and ast.unparse(node.value) == "sys.modules"]
        if not writes:
            return None
        detail = {"影响": "插件可能替换其他插件也在用的同名组件。若其他插件之后用错组件，原本能用的指令可能报错或不回复。尚未确认发生冲突。"}
        local = {Path(f).stem for f in files if "/" not in f and f.endswith(".py") and f != "main.py"}
        imports = {n.module.split(".")[0] for n in tree.body
                   if isinstance(n, ast.ImportFrom) and not n.level and n.module}
        shared = local & imports
        if shared:
            others = {f.split("/")[0].removesuffix(".py")
                      for name, row in inventory(instance).items() if name != proposal["plugin"]
                      for f in row.get("files", {})}
            detail["检查范围"] = "仅比对已登记的其他插件自带组件名称，不能排除动态加载或系统依赖冲突。"
            detail["本插件按通用名称引用的本地组件数"] = len(shared)
            detail["其中与其他插件同名的数量"] = len(shared & others)
        return detail
    except (OSError, KeyError, TypeError, ValueError, SyntaxError, RecursionError):
        return None
