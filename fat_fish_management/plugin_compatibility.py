"""Preflight uses package data only. Never import plugin code or run pip."""
import ast
import importlib.metadata
from pathlib import Path
from urllib.parse import urlsplit

from fat_fish_management.plugin_inventory import checksum, fingerprint, identifier

HOST = "4.29.3"
RISK = {"exec", "eval", "system", "Popen", "create_subprocess_shell", "run_until_complete",
        "set_event_loop", "send_group_msg", "send_private_msg", "call_action", "send_message",
        "send_msg", "add_job", "create_task", "set_provider", "register_platform_adapter"}
REGISTRIES = {"star_registry", "star_map", "star_handlers_registry", "sys.modules", "llm_tools"}


def source_key(value):
    if not value:
        return "upload"
    url = urlsplit(value)
    if url.scheme != "https" or not url.hostname or url.username or url.password:
        raise ValueError("请使用无凭据的 HTTPS 仓库或上传本地包")
    return "https://" + url.netloc.lower() + url.path.removesuffix("/").removesuffix(".git")


def dependencies(path, wheelhouse=None):
    from fat_fish_management.plugin_wheels import resolve
    if not path.exists():
        return {}, {}
    lines = []
    testing = False
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        if raw.strip().casefold() in {"# 测试依赖", "# test dependencies"}:
            testing = True
        elif raw.strip().casefold() in {"# 运行依赖", "# runtime dependencies"}:
            testing = False
        elif not testing:
            lines.append(raw.split("#", 1)[0].strip())
    try:
        return resolve([line for line in lines if line], wheelhouse)
    except ValueError as exc:
        raise ValueError(f"requirements.txt 依赖检查失败，未修改宿主环境。{exc}") from exc


def verify_dependencies(row):
    for key, version in row["dependencies"].items():
        if key in row.get("wheels", {}):
            continue
        current = HOST if key == "astrbot" else importlib.metadata.version(key)
        if current != version:
            raise ValueError(f"{key} 依赖版本已变更，请重新安装")


def inspect_package(directory, source="", installed=None, *, wheelhouse=None):
    import yaml
    from packaging.specifiers import SpecifierSet
    files = fingerprint(directory, staged=True)
    metadata = [directory / file for file in ("metadata.yaml", "metadata.yml") if file in files]
    if len(metadata) != 1:
        raise ValueError("请提供唯一的 metadata.yaml 或 metadata.yml")
    meta = yaml.safe_load(metadata[0].read_text(encoding="utf-8-sig"))
    if not isinstance(meta, dict) or not str(meta.get("version") or "").strip():
        raise ValueError("缺少插件元数据或版本")
    name = identifier(meta.get("name"))
    if HOST not in SpecifierSet(str(meta.get("astrbot_version") or "")):
        raise ValueError(f"metadata.yaml 需要不同的 AstrBot 版本，当前为 {HOST}")
    from fat_fish_management.plugin_wheels import DIRECTORY, stage
    if (directory / DIRECTORY).exists():
        raise ValueError("插件包含保留的依赖目录")
    lock, selected = dependencies(directory / "requirements.txt", wheelhouse)
    owned = (installed or {}).get(name, {}).get("modules", [])
    wheels, modules = stage(directory, selected, owned)
    if wheels:
        files = fingerprint(directory, staged=True)
    commands, routes = set(), set()
    review = []
    aliases = {}
    for file in sorted(files):
        if Path(file).suffix != ".py" or "tests" in Path(file).parts or Path(file).name.startswith("test_"):
            continue
        tree = ast.parse((directory / file).read_bytes(), filename=file)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                symbol = ast.unparse(node.func)
                key = symbol.split(".")[-1]
                action = None
                if key == "call_action" and node.args and isinstance(node.args[0], ast.Constant):
                    action = node.args[0].value
                if (symbol in {"context.send_message", "self.context.send_message", "asyncio.create_task"}
                        or key == "add_job" or action in ("get_group_member_info", "get_msg", "get_forward_msg", "send_poke")):
                    review.append({"file": file, "line": node.lineno, "capability": action or key})
                    continue
                if key in RISK or (key not in {"get", "items", "keys", "values"} and any(symbol.startswith(reg + ".") for reg in REGISTRIES)):
                    raise ValueError(f"{file}:{node.lineno} {key} 涉及后台、外发或宿主状态，请隔离复核")
                if key in {"command", "register_web_api", "register_plugin_page_api"} and node.args:
                    arg = node.args[0]
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        (commands if key == "command" else routes).add(arg.value)
            elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                    if any(reg in ast.unparse(target) for reg in REGISTRIES):
                        raise ValueError(f"{file}:{node.lineno} 写入宿主注册表，请隔离复核")
    for other, row in (installed or {}).items():
        if other == name:
            continue
        if set(modules).intersection(row.get("modules", [])):
            raise ValueError(f"与 {other} 的独立模块重名")
        if other.casefold() == name.casefold() or routes.intersection(row["routes"]):
            raise ValueError(f"与 {other} 的标识或路由冲突，请保留一个版本")
        for command in sorted(commands.intersection(row["commands"])):
            replacement = name + "_" + command
            if (not command.isidentifier() or replacement in commands
                    or any(replacement in item["commands"] for item in installed.values())):
                raise ValueError(f"与 {other} 的命令冲突，请在原生设置中调整别名")
            aliases[command] = replacement
    commands = {aliases.get(command, command) for command in commands}
    return {"review": review, "aliases": aliases, "name": name, "version": str(meta["version"]), "host": HOST, "source": source_key(source),
            "files": files, "sha256": checksum(files), "dependencies": lock, "commands": sorted(commands),
            "wheels": wheels, "modules": modules, "routes": sorted(routes), "trial": "not_run"}
