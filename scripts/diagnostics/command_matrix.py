"""Export the registered model routes and role-filtered help without an instance."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from fat_fish.commands.command_help import platform_help
from fat_fish.commands.registry import ALIASES, ROUTES, CommandRegistry, is_lookup
from fat_fish.core.identity import Role
from fat_fish.permissions.service import Admission


def catalog():
    registry = CommandRegistry(dict.fromkeys(ROUTES))
    for name, routes in ROUTES.items():
        menus = {}
        for platform in ("qq", "lark"):
            for private in (True, False):
                for role in (Role.OWNER, Role.ADMIN, Role.MEMBER, Role.VISITOR):
                    for moderator in ([False] if private or role >= Role.ADMIN else [True, False]):
                        if role < Role.MEMBER and moderator:
                            continue
                        admission = Admission("sample", role, "mention", not private and (moderator or role >= Role.ADMIN))
                        key = "/".join((platform, "private" if private else "group",
                                        "moderator" if moderator else role.name.lower()))
                        menu = platform_help(private, admission, [name], reminders=True, registry=registry,
                                             platform=platform, work_enabled=True)
                        if "当前会话没有此命令帮助" not in menu:
                            menus[key] = menu
        for selector, sizes in routes.items():
            args = [selector] + ["sample"] * (min(sizes) - 1) if selector else []
            proposal = registry.proposal(name, args)
            yield dict(name=name, selector=selector, arities=sorted(sizes), menus=menus,
                       aliases=[alias for alias, canonical in ALIASES.items() if canonical == name],
                       minimum_accepted=proposal is not None, minimum_lookup=bool(proposal and is_lookup(proposal)))


def export(directory):
    rows = list(catalog())
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "COMMAND_MATRIX.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = ["# 指令矩阵", "", f"共 {len(rows)} 个模型入口。参数个数含子命令。查询分类按最短参数样例计算。",
             "JSON 附 QQ 与飞书各角色的实际帮助文本。主菜单可见性不代表每个动作均获授权。",
             "显式专用入口另有 /owner、/invite、/link、/unlink、群内 @ 机器人准入、/memory panel 和 repair-card。",
             "本表验证模型参数形状和帮助渲染，未覆盖每个动作的业务副作用和实机权限。", "",
             "|命令|别名|参数数目|最短样例|主命令帮助场景数|", "|---|---|---|---|---|"]
    for row in rows:
        sizes = row["arities"]
        counts = f"{sizes[0]}–{sizes[-1]}" if len(sizes) > 8 else ",".join(map(str, sizes))
        kind = "查询" if row["minimum_lookup"] else "执行"
        lines.append(f'|/{row["name"]} {row["selector"]}|{",".join(row["aliases"])}|{counts}|{kind}|{len(row["menus"])}|')
    (directory / "COMMAND_MATRIX.md").write_text(chr(10).join(lines) + chr(10), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    export(parser.parse_args().directory)
