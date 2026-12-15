"""Translate admitted Work commands into structured local actions."""
import asyncio
import json
import re
import shlex
import time

from .context import WorkClarification, WorkFileArgumentError, WorkInputQuestion
from .project_intent import project_search, workspace_alias, natural_file_intent, _project_remember, _recent_project

from . import effects
from .presentation import (
    agent_receipt_text, edit_summary_text, effect_skip_text, evidence_text, failure_text, relative_name, screen_target_text,
)
from .protocol import TERMINAL
from .task_numbers import TaskNumberError, resolve_number, short_id, task_number
from .security import TRUSTED_GROUP, Requester, authorize, authorize_artifact_retry, verify_group_member
from .service import Origin


WORK_MENU = (
    ("status", "查看电脑状态"),
    ("screens", "列出显示器"),
    ("screenshot [对象]", "截取画面"),
    ("screenshot primary describe", "解读主屏画面"),
    ("screenshot window:应用名 [describe]", "截指定窗口，可解读文字"),
    ("list 目录 [子目录]", "浏览登记目录"),
    ("find 目录 关键词", "按名称查找文件"),
    ("get 目录 文件", "领取原文件"),
    ("save 目录 [recent]", "保存自己发送的附件"),
    ("overwrite 目录 [recent]", "覆盖同名文件，需确认"),
    ("run 脚本 [JSON参数]", "运行登记脚本"),
    ("project 子命令", "管理项目、组合检索文件或运行脚本"),
    ("agent [dsh|codex] 工作区 要求", "在登记工作区或记住的项目中运行任务"),
    ("models [dsh|codex]", "查看模型和思考强度"),
    ("edit [dsh|codex] 工作区 要求", "修改隔离副本"),
    ("apply 任务编号", "预览并确认应用补丁"),
    ("computer [--full] 工作区 窗口 要求", "操作登记窗口"),
    ("effect 类型 [对象]", "播放彩蛋"),
    ("effects [开关名] on|off|status", "管理彩蛋开关"),
    ("tasks", "列出任务"),
    ("show [编号]", "查看任务详情"),
    ("cancel [编号]", "取消任务"),
    ("fetch [编号]", "重新领取结果"),
    ("answer 编号 回答", "回答任务提问"),
)
SHARED_MENU = (("screenshot shared", "查看共享画面"), ("effect 类型", "在主屏播放彩蛋"))
PROJECT_MENU = (
    ("project list", "列出项目"),
    ("project remember 项目或路径 别名", "记住项目"),
    ("project forget 别名", "忘记项目"),
    ("project find 项目 [筛选] [线索]", "查找文件"),
    ("project get 项目 [筛选] [线索]", "查找并领取文件"),
    ("project run 项目 [--date 日期] 线索", "运行脚本"),
)
EFFECT_HELP = ('可用 /help work effect popup 查看按钮用法。彩蛋示例为 /work effect hearts 或 /work effect popup --text "实验结束了"。'
               '滚动弹幕和浮现文字分别用 danmaku 与 floating，可以重复使用 --text，或用 --theme 与 --count 生成文字。'
               f'滚动弹幕一次最多 {effects.DANMAKU_MAX_TEXTS} 条。')
STATE_TEXT = {
    "pending_submit": "待设备确认", "submitted": "设备已受理", "queued": "排队中", "running": "正在执行",
    "waiting_input": "等待回答", "waiting_approval": "等待确认", "paused": "已暂停",
    "succeeded": "已完成", "failed": "执行失败", "cancelling": "正在取消", "cancelled": "已取消",
    "expired": "已过期", "interrupted": "已中断", "outcome_unknown": "结果待核对", "rejected": "设备拒绝了任务",
}
TASK_TYPE_TEXT = {
    "device.status": "查询设备状态",
    "screen.list": "列出截图目标",
    "screen.capture": "截图",
    "file.list": "浏览目录",
    "file.find": "查找文件",
    "file.get": "发送文件",
    "file.stat": "核对同名文件",
    "file.put": "保存文件",
    "script.run": "运行脚本",
    "agent.run": "执行复杂任务",
    "agent.models": "查询可用模型",
    "project.lookup": "定位项目文件",
    "workspace.apply": "应用代码补丁",
    "effect.play": "播放彩蛋",
}


def system_text(text):
    from fat_fish.commands.usage_mode import system_text as notice
    return notice(text)


class DeferredWorkReceipt(str):
    """The Work service owns progress and result delivery for this submission."""

    def __new__(cls, task_id=None, action=None, result_hint=None):
        receipt = super().__new__(cls, "")
        receipt.task_id = task_id
        receipt.action = action
        receipt.result_hint = result_hint
        return receipt


def submission_receipt(service, row):
    if getattr(service, "progress_event", None) is None:
        return describe(row)
    action = row["action"]
    params = json.loads(row.get("params") or "{}")
    hint = None
    if action == "screen.capture":
        hint = "screen_description"
    if action == "project.lookup" and params.get("operation") in {"get", "find", "run", "remember"}:
        hint = "project_result"
    return DeferredWorkReceipt(row["id"], action, hint)


def task_type_text(row):
    action = row["action"]
    label = TASK_TYPE_TEXT.get(action, "电脑操作")
    if action in {"agent.run", "effect.play", "file.put"}:
        params = json.loads(row["params"])
        if action == "effect.play":
            if effect_name := effects.EFFECTS.get(params.get("effect")):
                label = "播放" + effect_name
        elif action == "file.put":
            if params.get("overwrite") is True:
                label = "覆盖同名文件"
        elif (engine := {"dsh": "DSH", "codex": "Codex"}.get(params.get("engine"))) is not None:
            if params.get("computer_use") is True:
                label = f"{engine} 操作本机应用"
            elif params.get("edit_workspace") is True:
                label = f"{engine} 准备代码补丁"
            elif params.get("mode") == "app":
                label = f"{engine} App 会话"
            elif params.get("mode") == "background":
                label = f"{engine} 后台任务"
    return label


def describe(row, *, details=False, show_type=False):
    state = STATE_TEXT.get(row["state"], "状态待核对")
    status = f"{task_type_text(row)}，{state}" if show_type else state
    reply = f"电脑任务 {short_id(row['id'])}：{status}。"
    if not details:
        return reply
    if show_type and row["action"] == "agent.run":
        params = json.loads(row.get("params") or "{}")
        if params.get("mode") == "app" and not params.get("computer_use"):
            origin = json.loads(row.get("origin") or "{}")
            source = origin.get("session_source") or params.get("resume_task_id")
            reason = origin.get("session_reason") or ("指定接续来源" if source else "未指定接续来源")
            choice = "接续" if params.get("resume_task_id") else "新开"
            reply += f"\n会话选择：{choice}（{reason}）。"
            if source:
                reply += f"关联任务 {short_id(source)}。"
    result = json.loads(row["result"] or "null")
    if row["action"] == "effect.play" and isinstance(result, dict):
        if selected := effects.popup_selection(json.loads(row.get("params") or "{}"), result):
            return reply + f"\n已选择「{selected}」。"
        if result.get("disposition") == "started":
            effect_name = result.get("effect")
            label = effects.EFFECTS.get(effect_name, "彩蛋") if isinstance(effect_name, str) else "彩蛋"
            return f"电脑已开始显示{label}。"
        if result.get("disposition") == "played":
            return reply + "\n动画已播放。"
        if result.get("disposition") == "suppressed":
            return f"电脑没有显示彩蛋，{effect_skip_text(result.get('reason'))}。"
    scoped = row["role"] in {"global_admin", TRUSTED_GROUP}
    if (row["action"] in {"script.run", "project.lookup"} and row["state"] == "failed" and row["code"] == "script_failed"
            and not scoped and isinstance(result, dict) and type(result.get("returncode")) is int):
        return reply + f"\n脚本退出码 {result['returncode']}。请查看返回的日志。"
    if row["state"] in {"failed", "rejected", "expired", "interrupted", "outcome_unknown"}:
        if scoped and row["action"] not in {"screen.capture", "effect.play"}:
            return reply
        reason = failure_text(row["action"], row["state"], row["code"], shared=scoped)
        return reply + f"\n原因：{reason}。"
    if scoped:
        return reply
    if isinstance(result, dict):
        if row["action"] == "device.status" and type(result.get("free_bytes")) is int:
            ready = "可用" if result.get("desktop_ready") is True else "不可用"
            reply += f"\n交互桌面：{ready}，Worker 数据盘剩余 {result['free_bytes'] / (1024 ** 3):.1f} GiB。"
            if isinstance(result.get("monitors"), list):
                displays = [label for name in result["monitors"][:32]
                            if (label := screen_target_text(name))]
                if displays:
                    reply += "\n显示器：" + "、".join(displays)
            return reply
        if row["action"] == "screen.capture" and row["state"] == "succeeded":
            return reply
        if row["action"] == "screen.list" and isinstance(result.get("targets"), list):
            targets = [label for name in result["targets"][:32] if (label := screen_target_text(name))]
            return reply + "\n" + ("可用截图目标：" + "、".join(targets) if targets else "没有可用的截图目标。")
        if row["action"] in {"file.list", "file.find", "project.lookup"} and isinstance(result.get("items"), list):
            items = ["・" + name for item in result["items"][:10]
                     if isinstance(item, dict) and (name := relative_name(item.get("path")))]
            if result.get("truncated") or len(result["items"]) > 10:
                items.append("更多结果可通过缩小目录或关键词范围查看。")
            return reply + "\n" + ("\n".join(items) or "没有匹配的文件。")
        if row["action"] == "file.put" and (name := relative_name(result.get("path"))):
            return reply + "\n已保存为 " + name + "。"
        if row["action"] == "script.run" and type(result.get("returncode")) is int:
            return reply + f"\n脚本退出码 {result['returncode']}。"
        if row["action"] == "workspace.apply" and result.get("applied") is True:
            return reply + "\n补丁已应用到原工作区。"
        edit_task = (row["action"] == "agent.run"
                     and json.loads(row.get("params") or "{}").get("edit_workspace") is True)
        summary = (edit_summary_text(result, limit=1500) if edit_task else
                   evidence_text(result.get("summary") or result.get("text"), limit=1500))
        if row["action"] == "agent.run":
            summary = agent_receipt_text(summary, result)
        if summary:
            reply += "\n结果摘要：" + summary
        status = result.get("status")
        if isinstance(status, str) and status in STATE_TEXT:
            reply += "\n运行状态：" + STATE_TEXT[status] + "。"
        if row["action"] == "agent.run" and result.get("can_continue") is True:
            reply += "\n可在对应应用中继续此会话。"
        if row["action"] == "agent.models":
            choices = [f"・{entry.get('engine', '')} {entry.get('model', '')} · {', '.join(entry.get('efforts') or [])}"
                       for entry in result.get("models", [])[:30] if isinstance(entry, dict)]
            reply += "\n" + (evidence_text("\n".join(choices), limit=2400) or "当前没有可用模型。")
    return reply


def _file_argument(args, command_text):
    sub, root = args[:2]
    value = " ".join(args[2:])
    if command_text:
        prefix = command_text.strip().split(None, 3)
        if len(prefix) >= 3 and prefix[0].lower() == "/work" and prefix[1:3] == [sub, root]:
            value = prefix[3] if len(prefix) == 4 else ""
    if len(value) >= 2 and value[0] == value[-1] == '"':
        value = value[1:-1]
    if '"' in value:
        raise WorkFileArgumentError("请用一对英文双引号完整包住文件路径或搜索关键词。")
    if any(ord(char) < 32 for char in value) or (sub != "find" and any(char in "<>|?*" for char in value)):
        raise WorkFileArgumentError("文件路径或搜索词含有不支持的字符，请核对后重试。")
    if not value and sub != "list":
        raise WorkFileArgumentError("请提供文件相对路径或搜索关键词。")
    return {"root": root, "query" if sub == "find" else "path": value}


def agent_parameters(args, *, edit=False, natural=False):
    args = list(args)
    engine = "codex" if edit else "dsh"
    if args and args[0] in {"dsh", "codex"}:
        engine = args.pop(0)
    mode = "app"
    if args and args[0] in {"background", "app", "--app", "--background"}:
        mode = args.pop(0).removeprefix("--")
    options = {}
    while args and args[0] in {"--continue", "--new", "--model", "--effort"}:
        option = args.pop(0)
        if option == "--new":
            options["new"] = True
            continue
        if natural and option == "--continue" and (not args or args[0].startswith("--")):
            options["resume_requested"] = True
            continue
        if not args or natural and args[0].startswith("--"):
            raise WorkFileArgumentError(f"请在 {option} 后填写对应的值。")
        value = args.pop(0)
        key = {"--continue": "resume_task_id", "--model": "model", "--effort": "effort"}[option]
        if option == "--continue":
            value = task_number(value)
        elif not re.fullmatch(r"[\w./:-]{1,100}", value):
            raise WorkFileArgumentError(f"{option} 的值含有不支持的字符或超出长度限制。")
        options[key] = value
    if natural and any(arg.startswith("--") for arg in args):
        raise WorkFileArgumentError("不支持该引擎选项或顺序。请在工作区前使用 app、background、--new、--continue、--model 或 --effort。")
    if natural and len(args) == 1:
        workspace, goal = "", args[0]
    elif len(args) >= 2 and (natural or workspace_alias(args[0])):
        workspace, goal = args[0], " ".join(args[1:])
    else:
        raise WorkFileArgumentError("请提供有效的登记工作区别名及任务内容。")
    if "new" in options and options.keys() & {"resume_task_id", "resume_requested"}:
        raise WorkFileArgumentError("--new 与 --continue 只能选择一项。")
    if not 0 < len(goal.strip()) <= 1200 or "\x00" in goal:
        raise WorkFileArgumentError("任务内容需为 1 到 1,200 个字符，且不得包含空字符。")
    if options.get("model") == "inherit" or options.get("effort") == "inherit":
        for key in ("model", "effort"):
            if options.get(key) == "inherit":
                options.pop(key)
        options["reuse_model"] = True
    return {"engine": engine, "mode": mode, "workspace_id": workspace, "goal": goal, **options,
            **({"edit_workspace": True} if edit else {})}


async def _route_agent(service, requester, message, params, **routing):
    from .session_router import SessionChoiceError, choose_session
    try:
        return await choose_session(service, requester, message, params, **routing)
    except SessionChoiceError as exc:
        raise WorkFileArgumentError(str(exc)) from exc


async def validate_agent_proposal(service, requester, message, args, *, context=None, event=None):
    """Only read session state here. Dispatch rechecks it before creating the task."""
    from .session_router import session_intent

    if tuple(args[:2]) == ("computer", "--native") and len(args) == 3:
        if requester.role != "owner" or message.conversation.provider.platform != "qq":
            return "仅支持 QQ 主人私聊。"
        intent = await session_intent(context, event.unified_msg_origin, message.text)
        if not intent or intent["action"] != "desktop":
            return "请明确要操作的桌面应用与目标，单纯截图请用 work screenshot。"
        return None
    if args[:1] == ("computer",):
        return "操作普通应用请使用 work computer --native 操作要求。项目任务才使用 work agent。"
    if args[:1] not in {("agent",), ("edit",)}:
        return None
    if requester.role != "owner":
        return "当前身份无权执行此操作。"
    try:
        params = agent_parameters(args[1:], edit=args[0] == "edit", natural=True)
        origin = getattr(event, "unified_msg_origin", None)
        intent = await session_intent(context, origin, message.text, quoted=bool(message.reply_to))
        await _route_agent(service, requester, message, params, original_text=message.text,
                           intent=intent, context=context, origin=origin)
        if event is not None:
            event.set_extra("_ffa_work_session_intent", (message.text, tuple(args), intent))
    except (WorkFileArgumentError, TaskNumberError) as error:
        return str(error)
    except PermissionError:
        return "无法核对这个聊天中的原任务。"


def direct(args, *, command_text=None, natural=False):
    sub = args[0]
    if (sub == "project" and not natural and command_text
            and command_text.strip().split(None, 2)[:2] == ["/work", "project"]):
        args = shlex.split(command_text, posix=False)[1:]
    if sub == "status" and len(args) == 1:
        return "device.status", {}
    if sub == "screens" and len(args) == 1:
        return "screen.list", {}
    if sub == "screenshot":
        from .screens import capture_params

        return "screen.capture", capture_params(args[1:], natural=natural)
    if sub == "list" and len(args) >= 2:
        return "file.list", _file_argument(args, command_text)
    if sub in {"find", "get"} and len(args) >= 3:
        return {"find": "file.find", "get": "file.get"}[sub], _file_argument(args, command_text)
    if sub == "effect":
        return "effect.play", effects.parse(args[1:], command_text, natural=natural)
    if sub == "run" and len(args) >= 2:
        params = json.loads(" ".join(args[2:])) if len(args) > 2 else {}
        if isinstance(params, dict):
            return "script.run", {"script_id": args[1], "args": params}
    if sub == "agent":
        return "agent.run", agent_parameters(args[1:], natural=natural)
    if sub == "models" and (len(args) == 1 or len(args) == 2 and args[1] in {"dsh", "codex"}):
        return "agent.models", {"engine": args[1]} if len(args) == 2 else {}
    if sub == "project" and args[1:] == ["list"]:
        return "project.lookup", {"operation": "list"}
    if sub == "project" and len(args) == 3 and args[1] == "forget":
        return "project.lookup", {"operation": "forget", "project": args[2].strip('"')}
    if sub == "project" and args[1:2] == ["remember"]:
        project = args[2].strip('"') if len(args) >= 3 and args[2] != "-" else ""
        return "project.lookup", {"operation": "remember", "project": project, "query": " ".join(args[3:]).strip('"')}
    if sub == "project" and len(args) >= 4 and args[1] in {"find", "get", "run"}:
        return "project.lookup", project_search(args[1], args[2], list(args[3:]))
    raise ValueError("Invalid Work command")


_EXAMPLE_TASK = "123e4567"
_WORK_EXAMPLES = {
    "agent": "/work agent codex lab-codex 检查训练日志",
    "apply": f"/work apply {_EXAMPLE_TASK}",
    "answer": f"/work answer {_EXAMPLE_TASK} 选择第一项",
    "cancel": f"/work cancel {_EXAMPLE_TASK}",
    "computer": "/work computer reports editor 检查当前文档",
    "edit": "/work edit codex lab-codex 修正文档标题",
    "effect": '/work effect danmaku --theme "周末" --count 12',
    "fetch": f"/work fetch {_EXAMPLE_TASK}",
    "find": "/work find reports epoch20",
    "get": '/work get reports "report.txt"',
    "list": "/work list reports",
    "models": "/work models codex",
    "overwrite": "/work overwrite reports recent",
    "project": "/work project list",
    "run": '/work run train {"epochs":2}',
    "save": "/work save reports recent",
    "screens": "/work screens",
    "screenshot": "/work screenshot primary",
    "show": f"/work show {_EXAMPLE_TASK}",
    "status": "/work status",
    "tasks": "/work tasks",
}
_PROJECT_EXAMPLES = {
    "find": "/work project find Python学习 迭代器",
    "forget": "/work project forget Python学习",
    "get": "/work project get Python学习 lesson9.py",
    "list": "/work project list",
    "remember": '/work project remember "G:\\My Projects\\Python" Python学习',
    "run": "/work project run Python学习 train.py",
}


def _work_usage(problem, args):
    if problem.startswith("--new 与 --continue"):
        return problem
    sub = args[0]
    example = _WORK_EXAMPLES.get(sub)
    if sub == "project" and len(args) > 1:
        example = _PROJECT_EXAMPLES.get(args[1], example)
    elif sub == "effect" and len(args) > 1:
        example = {
            "fireworks": "/work effect fireworks --seconds 5",
            "hearts": "/work effect hearts --seconds 5",
            "popup": '/work effect popup --text "实验结束了"',
            "floating": '/work effect floating --text "周末快乐" --position center',
        }.get(args[1], example)
    if example and example not in problem:
        problem += f" 例如 {example}"
    return problem


def _invalid_work_argument(sub, args, error):
    if sub == "effect":
        return effects.argument_problem(error)
    if sub in {"apply", "cancel", "show", "fetch", "answer"}:
        if len(args) < 2:
            return "请提供电脑任务编号。"
        if sub == "answer" and len(args) < 3:
            return "请在任务编号后填写要转交的回答。"
        return "请核对电脑任务编号和附加内容。"
    if sub in {"status", "screens", "tasks"}:
        return f"/work {sub} 不需要附加参数。"
    if sub == "screenshot":
        return "请指定截图目标，例如 /work screenshot window:Typora describe 或 /work screenshot primary describe。"
    if sub == "list":
        return "请提供已登记的目录别名。"
    if sub in {"find", "get"}:
        required = "要发送的文件相对路径" if sub == "get" else "搜索关键词"
        return f"请提供{required}。" if len(args) == 2 else f"请提供已登记的目录别名及{required}。"
    if sub in {"save", "overwrite"}:
        return "请提供已登记的目录别名。使用最近发出的文件时，可在别名后加 recent。"
    if sub == "run":
        return "请提供已登记的脚本别名。脚本参数需为 JSON 对象，例如 {}。"
    if sub in {"agent", "edit"}:
        return "请核对引擎选项、工作区别名和任务内容。"
    if sub == "models":
        return "查询模型时可省略引擎，或填写 dsh 或 codex。"
    if sub == "computer":
        return "请提供已登记的工作区别名、窗口别名，以及要执行的操作。"
    if sub == "project":
        return {
            "forget": "请提供要移除的项目别名。",
            "list": "列出项目时不需要附加参数。",
            "find": "请提供项目名与搜索线索。",
            "get": "请提供项目名与想领取的文件线索。",
            "run": "请提供项目名与要运行的脚本线索。",
            "remember": "请提供项目名或完整目录，以及要使用的项目别名。",
        }.get(args[1] if len(args) > 1 else "", "请指定项目操作，例如查找、取文件、运行脚本或记住项目。")
    return "未识别这项电脑操作。可用 /work help 查看支持的操作。"


def work_argument_feedback(args):
    problem = ValueError("Missing effect" if args == ["effect"] else "Invalid Work command")
    return _work_usage(_invalid_work_argument(args[0], args, problem), args)


SWITCH_HELP = ("主人私聊用 /work effects on|off|status 管理全部彩蛋，"
               "用 /work effects 开关名 on|off|status 单独管理。总开关保留分项设置。"
               "动画（animation）统一管理爱心、烟花等动画。可选 " + "、".join(effects.EFFECT_SWITCHES) + "。")


def work_help(role, path):
    from fat_fish.commands.command_help import render_help
    menu = {"owner": WORK_MENU, "global_admin": SHARED_MENU + (("fetch 编号", "重新领取自己的共享截图"),),
            TRUSTED_GROUP: SHARED_MENU}[role]
    root = render_help("work", menu) + "\n/help work 子命令 — 查看详细用法"
    if not path:
        return root
    sub, *tail = path
    if role != "owner" and sub not in {"screenshot", "effect"} and not (role == "global_admin" and sub == "fetch"):
        return "当前会话没有此命令帮助。"
    if sub == "effects":
        if tail and (key := effects.switch_name(tail[0])) in effects.EFFECT_SWITCHES:
            return f"/work effects {tail[0]} on|off|status — 可开启、关闭或查询{effects.EFFECT_SWITCHES[key]}（{key}）。"
        return SWITCH_HELP
    if sub == "effect":
        if tail == ["popup"]:
            return ('/work effect popup --text "开始吗？" --button 开始 --button 稍后 — 最多四个按钮。'
                    '选择发回原会话，可信 QQ 群内所有人可见。')
        if tail and tail[0] in effects.EFFECTS:
            return _work_usage(effects.EFFECTS[tail[0]], path)
        return EFFECT_HELP + "可选 " + "、".join(effects.EFFECTS) + "。"
    if sub in {"agent", "edit", "models"}:
        engine = tail[0] if tail and tail[0] in {"dsh", "codex"} else "dsh|codex"
        if sub == "models":
            return f"/work models {engine} — 查询可用模型和思考强度。省略引擎可查看两者。"
        verb = "修改隔离副本" if sub == "edit" else "运行任务"
        return (f"/work {sub} {engine} [app|background] [--new|--continue 任务编号] "
                f"[--model 模型] [--effort 强度] 工作区或项目别名 任务内容 — {verb}。"
                "接续原会话请使用 app。含空格的别名请用英文双引号括起。")
    if sub == "screenshot" and role == "owner":
        return "/work screenshot [primary|shared|显示器编号|窗口别名|window:应用名] [describe] — 截图。主屏或指定窗口可加 describe 解读，例如 /work screenshot window:Typora describe。"
    if sub == "computer":
        return "/work computer --native 要求 — 委托官方 DSH 操作应用，无需项目别名。\n/work computer [--full] 工作区别名 窗口别名 要求 — 使用登记窗口。"
    if sub == "project":
        rows = [row for row in PROJECT_MENU if not tail or row[0].split()[1] == tail[0]]
        body = render_help("work", rows or PROJECT_MENU)
        if not tail or tail[0] in {"find", "get"}:
            body += ("\n项目可填别名、目录线索、完整路径或 -。筛选和线索至少填一项。"
                     "\n筛选可组合 --type log,txt、--location 目录、--date 日期或 --from 起日 --to 止日，日期用 YYYY-MM-DD。")
        return body
    if sub == "screenshot" and role != "owner":
        return "/work screenshot shared — 查看共享画面。"
    for syntax, description in menu:
        if syntax.split()[0] == sub:
            return render_help("work", [(syntax, description)])
    return root


async def handle(service, runtime, message, admission, args, *, resend=None, event=None,
                 pending_actions=None, effect_generate=None, natural=None, original_text=None, project_drafts=None,
                 intent_context=None, intent_origin=None, verified_selection=False):
    requester = Requester.from_admission(admission, message)
    if service is None:
        return WorkClarification("电脑任务入口尚未启用。")
    if not args or args[0] == "help" or args[-1] == "help" and len(args) <= 3 and args[0] in {"effect", "effects", "project"}:
        return work_help(requester.role, args[1:] if args[:1] == ["help"] else args[:-1])
    sub = args[0]
    if requester.role == TRUSTED_GROUP and sub not in {"screenshot", "effect"}:
        raise PermissionError("Work group action denied")
    if requester.role != "owner" and sub not in {"screenshot", "effect", "fetch"}:
        raise PermissionError("Work action denied")
    try:
        if sub == "answer" and natural is True:
            # The management model must not supply a task ID or decision from chat history.
            if (len(args) < 3 or not original_text or args[1] not in original_text
                    or " ".join(args[2:]) not in original_text.replace(args[1], "")):
                return WorkClarification("请引用电脑任务提问直接回答，或发送 /work answer 任务号 回答。")
        if sub in {"apply", "show", "fetch", "answer", "cancel"} and len(args) >= 2:
            args = [sub, await resolve_number(service.store, requester, args[1]), *args[2:]]
        if sub == "effects":
            if (len(args) not in {2, 3} or args[-1] not in {"on", "off", "status"}
                    or len(args) == 3 and effects.switch_name(args[1]) not in effects.EFFECT_SWITCHES):
                return SWITCH_HELP
            return await asyncio.to_thread(effects.manage, service, args[1:])
        if sub == "apply":
            from .patches import preview_patch

            if pending_actions is None:
                return "请在原私聊直接发送 /work apply 补丁来源任务编号。"
            if len(args) != 2:
                raise ValueError("Invalid patch source")
            return await preview_patch(service, runtime, pending_actions, message, admission, args[1])
        if sub == "computer":
            from .approvals import preview_computer, submit_computer

            if pending_actions is None:
                return "请在原私聊直接发送 /work computer [--full] 工作区别名 窗口别名 操作要求。"
            if tuple(args[1:2]) == ("--native",):
                goal = original_text if natural else " ".join(args[2:])
                if not goal or not goal.strip() or len(goal) > 1200 or "\x00" in goal:
                    raise ValueError("Invalid native goal")
                return await preview_computer(runtime, pending_actions, message, admission,
                                              ("@official-cua", "@native", goal), natural=natural)
            if natural:
                return "自然语言仅支持原生窗口操作预览。"
            full = args[1:2] == ["--full"]
            inputs = args[2:] if full else args[1:]
            if (len(inputs) < 3 or any(not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", alias) for alias in inputs[:2])):
                raise ValueError("Invalid Work computer selectors")
            goal = " ".join(inputs[2:])
            if not 0 < len(goal.strip()) <= 1200 or "\x00" in goal:
                raise ValueError("Invalid Work computer goal")
            selectors = (*inputs[:2], goal)
            if full:
                if message.conversation.provider.platform != "qq":
                    return "请在 QQ 主人私聊使用本机应用的完全模式。"
                return await submit_computer(service, runtime, message, admission, message.event_id, selectors,
                                             Origin.quote_message_id(message), full=True)
            return await preview_computer(runtime, pending_actions, message, admission, selectors)
        if sub in {"save", "overwrite"} and event is not None:
            from pathlib import Path
            from fat_fish.adapters.onebot_files import receive_private_file
            from fat_fish.communication.model import NotSubmitted

            recent = len(args) == 3 and args[2] == "recent"
            if len(args) != 2 and not recent:
                raise ValueError("Invalid Work file selection")
            if sub == "overwrite" and pending_actions is None:
                return "请在 QQ 私聊引用自己刚发送的同名文件，直接输入 /work overwrite 目录。"
            if sub == "overwrite" and pending_actions.peek(
                    (admission.principal_id, message.sender.storage_key), message.conversation.storage_key) is not None:
                return "请先处理当前待确认操作，再发起同名覆盖。"
            slot = runtime.connections.get(message.conversation.provider)
            if slot is None or message.conversation.provider.platform != "qq":
                return "当前平台未开放电脑文件接收。"
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", args[1]):
                raise ValueError("Invalid Work root selector")
            link = service.transport.link
            required = {"file.put", "file.stat"} if sub == "overwrite" else {"file.put"}
            if link is None or not required <= set(link.capabilities):
                return "当前电脑未连接或未开放文件接收。"
            def allowed():
                try:
                    return Requester.from_admission(runtime.authorize(message), message) == requester
                except PermissionError:
                    return False
            try:
                artifact = await receive_private_file(slot.provider, event, message, service.upload_root, allowed,
                                                      recent=recent)
            except NotSubmitted:
                return ("无法读取这份 QQ 文件。请引用自己在原私聊刚发的文件；"
                        f"如果客户端无法引用，只发一份文件后使用 /work {sub} 目录 recent。")
            room = message.conversation
            origin = Origin.from_message(message)
            try:
                if not allowed():
                    raise PermissionError("Work authorization changed during file download")
                remember = getattr(runtime, "record_context_delivery", None)
                if remember is not None:
                    from .context import ReceivedWorkFile, text_excerpt

                    excerpt = await asyncio.to_thread(text_excerpt, artifact["filename"], artifact["path"])
                    if not allowed():
                        raise PermissionError("Work authorization changed during file download")
                    remember(requester.principal, room, ReceivedWorkFile(artifact["filename"], excerpt))
                if sub == "overwrite":
                    action, params = "file.stat", {"root": args[1], "path": artifact["filename"]}
                else:
                    action = "file.put"
                    params = {"root": args[1], "filename": artifact["filename"], "artifact_id": artifact["artifact_id"]}
                revision = await asyncio.to_thread(runtime.identities.authorization_revision)
                row = await service.submit(requester, message.event_id, action, params, origin,
                                           policy_revision=revision, upload=artifact)
            except BaseException:
                Path(artifact["path"]).unlink(missing_ok=True)
                raise
            return submission_receipt(service, row)
        if sub == "tasks" and len(args) == 1:
            rows = await asyncio.to_thread(service.store.list_for, requester)
            return "\n".join(describe(row, show_type=True) for row in rows[:10]) or "当前会话没有电脑任务。"
        if sub in {"show", "cancel", "fetch"} and len(args) == 2:
            task_id = args[1]
            row = await service.owned(requester, task_id)
            if sub == "show":
                if row["state"] == "outcome_unknown":
                    await service.refresh(row)
                text = describe(row, details=True, show_type=True)
                item = await asyncio.to_thread(service.store.pending_delivery, row["id"])
                if item and item["issue"] in {"failed", "uncertain"}:
                    text += "\n无法确认结果已送达。如有附件，可用 /work fetch " + short_id(row["id"]) + " 重新取回。"
                return text
            if sub == "fetch":
                authorize_artifact_retry(row)
                if resend is not None:
                    note = await resend(row["id"], retry=True, preview_id=message.event_id)
                    if note is True:
                        return DeferredWorkReceipt()
                    if note:
                        return note
                return "这项任务目前没有可重新发送的产物。"
            if row["state"] in TERMINAL | {"rejected"}:
                return describe(row)
            await service.control(requester, row["id"], "task.cancel")
            return DeferredWorkReceipt()
        if sub == "answer" and len(args) >= 3:
            from .approvals import pending_request

            row = await service.owned(requester, args[1])
            request = pending_request(row)
            answer = " ".join(args[2:])
            if row["state"] != "waiting_input" or request is None:
                return "电脑任务当前没有可回答的问题。"
            if not 0 < len(answer.strip()) <= 2000 or "\x00" in answer:
                raise ValueError("Invalid Work response")
            await service.control(requester, row["id"], "task.answer", request_id=request[0], answer=answer)
            return "已转交回答，请以电脑任务回执为准。"
        if sub in {"agent", "edit"} and natural is not True and message.text.startswith(f"/work {sub} "):
            args = [arg.strip('"') for arg in shlex.split(message.text, posix=False)[1:]]
        if sub == "edit":
            action, params = "agent.run", agent_parameters(args[1:], edit=True, natural=natural is True)
        else:
            action, params = direct(args, command_text=message.text, natural=natural is True)
        if action == "screen.capture" and natural is True and requester.role == "owner":
            from .screens import resolve_application

            params = await resolve_application(params, original_text, intent_context, intent_origin)
            allowed = event.get_extra("_ffa_platform_authorize") if hasattr(event, "get_extra") else None
            if allowed and not await asyncio.to_thread(allowed):
                return WorkClarification("当前会话权限已变化，未提交截图。")
        summary_segments = None
        if action == "agent.run":
            intent = None
            text = original_text if natural is True else None
            if text is not None:
                from .session_router import session_intent
                cached = event.get_extra("_ffa_work_session_intent") if hasattr(event, "get_extra") else None
                if cached and cached[:2] == (text, tuple(args)):
                    intent = cached[2]
                else:
                    intent = await session_intent(intent_context, intent_origin, text, quoted=bool(message.reply_to))
                summary_segments = (intent or {}).get("segments")
            _, session_source, session_reason = await _route_agent(
                service, requester, message, params, original_text=text,
                intent=intent, context=intent_context, origin=intent_origin)
            link = getattr(getattr(service, "transport", None), "link", None)
            if (link is not None and params.keys() & {"model", "effort", "reuse_model", "resume_task_id"}
                    and "agent.sessions" not in link.capabilities):
                return "当前电脑的 Worker 需要升级，才能选择模型或接续原任务。"
        project_delivery = None
        if action == "project.lookup":
            if params["operation"] == "remember":
                params = await _project_remember(params, original_text if natural is True else None, requester,
                                                 project_drafts, intent_context, intent_origin)
                if isinstance(params, WorkInputQuestion):
                    return params if natural is True else WorkInputQuestion(_work_usage(str(params), args))
            elif params["operation"] == "run" and not params["project"]:
                params["project"] = await _recent_project(service, requester, message)
        if natural is True and original_text and (action in {"file.get", "file.find"}
                or action == "project.lookup" and params["operation"] in {"get", "find"}):
            if verified_selection:
                if action == "project.lookup":
                    params["search_text"] = original_text.strip()[:1200]
                    project_delivery = params["operation"] == "get"
            else:
                action, params, project_delivery = await natural_file_intent(
                    service, requester, action, params, original_text, intent_context, intent_origin, event)
        if action == "effect.play":
            await asyncio.to_thread(effects.check_enabled, service, params["effect"])
            if effects.interactive_popup(params) and message.conversation.provider.platform not in {"qq", "lark"}:
                return "带按钮的弹窗需要从可信 QQ 群或 QQ、飞书私聊发起。"
            if requester.role != "owner" and params.get("target", "primary") != "primary":
                raise PermissionError("Only primary display effects are allowed")
            if natural is True:
                params = await effects.bind_danmaku_count(params, original_text, intent_context, intent_origin)
            if "theme" in params or (params["effect"] == "popup" and "title" not in params):
                if requester.role == TRUSTED_GROUP:
                    await verify_group_member(runtime, message.sender, message.conversation)
                params = await effects.prepare(params, message, event, runtime, effect_generate)
                if Requester.from_admission(await asyncio.to_thread(runtime.authorize, message), message) != requester:
                    raise PermissionError("Work effect authorization changed")
        if action == "agent.run" and natural is None:
            natural = not message.text.lstrip().startswith("/")
        origin = Origin.from_message(message, trust_revision=requester.trust_revision,
                                     native_quote=(action in {"agent.run", "project.lookup"}
                                                   or (requester.role == TRUSTED_GROUP and effects.interactive_popup(params))),
                                     natural=natural if action in {"agent.run", "screen.capture"} else project_delivery,
                                     summary_segments=summary_segments)
        if action == "agent.run" and params.get("mode") == "app":
            from dataclasses import replace
            origin = replace(origin, session_source=session_source, session_reason=session_reason)
        if requester.role == TRUSTED_GROUP:
            params = authorize(requester, action, params)
            actor, room = message.sender, message.conversation
            await verify_group_member(runtime, actor, room)
            current = await asyncio.to_thread(runtime.permissions.conversation, actor, room, mentions=message.mentions)
            if Requester.from_conversation(current, actor, room) != requester:
                raise PermissionError("Work group authorization changed")
        revision = await asyncio.to_thread(runtime.identities.authorization_revision)
        if action == "agent.run" and hasattr(event, "get_extra"):
            allowed = event.get_extra("_ffa_platform_authorize")
            if allowed and not await asyncio.to_thread(allowed):
                return WorkClarification("当前会话权限已变化，未提交电脑任务。")
        row = await service.submit(requester, message.event_id, action, params, origin, policy_revision=revision)
        if project_drafts is not None and action == "project.lookup" and params["operation"] == "remember":
            project_drafts.pop(requester, None)
        return submission_receipt(service, row)
    except NotImplementedError:
        return WorkClarification("当前电脑未提供该能力。")
    except ConnectionError:
        return WorkClarification("电脑当前未连接。")
    except (effects.EffectDisabledError, TaskNumberError) as error:
        return WorkClarification(str(error))
    except (WorkFileArgumentError, effects.EffectPreparationError) as error:
        return WorkClarification(_work_usage(str(error), args))
    except ValueError as error:
        return WorkClarification(_work_usage(_invalid_work_argument(sub, args, error), args))
