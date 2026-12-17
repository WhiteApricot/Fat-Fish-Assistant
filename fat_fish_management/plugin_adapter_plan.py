"""Declarative compatibility advice from trusted local evidence, never an installer."""
from collections import Counter
import json
import re

from fat_fish_management import plugin_review


# Reasons come from host policy, never from an uploaded plugin or model text.
_OPTIONS = {
    "command_conflict": ("command_alias", "指令与肥鱼助手自带指令重名，只改新插件的指令名，保留原指令。"),
    "stale_receipt": ("respect_native_name", "原生设置已改好指令名称，沿用现有名称，避免重复改名。"),
    "managed_service": ("service_guard", "独立面板遇到端口占用会尝试终止其他程序。"
                        "仅允许本机访问、跳过端口清理并在占用时放弃面板启动，保留主插件。必须由用户确认。"),
    "managed_storage": ("data_directory", "插件安装目录只读，改用该插件自己的数据目录保存文件。"),
}
PATCHES = tuple(name for name, _ in _OPTIONS.values())
_BINDING = ("plugin", "sha256", "release", "astrbot", "aliases")


def _manual(reason):
    return {"decision": "manual", "patches": [], "summary": reason}


def _eligible(p, evidence, allowed):
    if (not isinstance(evidence, dict)
            or set(evidence) != {*_BINDING, "native", "managed", "native_settings"}
            or evidence["native"] != "pass" or evidence["native_settings"] != "insufficient"
            or any(evidence[key] != p[key] for key in _BINDING)
            or not isinstance(allowed, (tuple, list, set, frozenset))
            or any(name not in PATCHES for name in allowed)):
        return False
    option = _OPTIONS.get(evidence["managed"])
    if not option or option[0] not in allowed:
        return False
    aliases = p["aliases"]
    if not isinstance(aliases, dict):
        return False
    if option[0] == "command_alias":
        return bool(aliases) and all(
            isinstance(old, str) and old.isidentifier() and isinstance(new, str)
            and re.fullmatch(re.escape(old) + r"[1-9][0-9]*", new)
            for old, new in aliases.items())
    return not aliases or plugin_review.numbered(p)


def _parse(text, patch):
    def unique(pairs):
        if len(dict(pairs)) != len(pairs):
            raise ValueError("重复字段")
        return dict(pairs)

    if not isinstance(text, str) or len(text) > 2048:
        raise ValueError("无有效结果")
    result = json.loads(text, object_pairs_hook=unique)
    if (not isinstance(result, dict) or set(result) != {"decision", "patches", "summary"}
            or (result["decision"], result["patches"]) not in (("adapt", [patch]), ("manual", []))):
        raise ValueError("方案超出范围")
    summary = result["summary"]
    if (not isinstance(summary, str) or len(summary) > 240 or not summary.isprintable()
            or not re.search(r"[\u4e00-\u9fff]", summary)
            or re.search(r"[/\\<>{}\x60]|www\.", summary, re.I)):
        raise ValueError("无效说明")
    return result


async def plan_adaptation(instance, p, evidence, *, allowed=PATCHES):
    """Select a host-defined patch only for a proven managed-only incompatibility.

    The caller supplies local policy evidence and the subset it can actually apply.
    No live comparison, installation, approval or grant occurs here.
    """
    from fat_fish.external_platform.dsh_launcher import configured_dsh, SessionScope

    async def current():
        return (_eligible(p, evidence, allowed)
                and plugin_review._request(instance, p["plugin"], p["sha256"])["proposal"] == p)

    try:
        if not await current():
            return _manual("未确认问题只出在肥鱼助手，或没有可用的调整方式。请先核对原生设置。")
        reason = evidence["managed"]
        patch, description = _OPTIONS[reason]
        worker = configured_dsh(scratch_root=instance / "private")
        if worker is None:
            return _manual("DeepSeek Harness 未启用，请手动检查。")
        counts = Counter(i["capability"] if i["capability"] in plugin_review.CHECKS
                         else "other" for i in p["review"])
        facts = {"检查结果和可选处理方式": description, "可选项": patch,
                 "指令改名数量": len(p["aliases"]), "调用计数": counts}
        prompt = (
            "请判断一个 AstrBot 插件的兼容性方案。宿主已定位调用位置并提供受限的兼容措施。"
            "只评估给出的调整是否对症。权限与安全由独立流程审核，不能在这里批准安装或授予权限。"
            "适合就返回 decision 为 adapt，patches 为只含所给可选项标识的数组。"
            "无法确定或无法解决则返回 decision 为 manual，patches 为空数组。"
            "另用 summary 写一两句简短中文给普通用户，说明影响与建议。不要写标识、链接、路径、代码或命令，"
            "不要声称已经安装或测试。只返回包含这三个键的 JSON 对象，不使用 Markdown，不调用工具。"
            "资料：" + json.dumps(facts, ensure_ascii=False)
        )
        scope = SessionScope("market", "local", "adaptation-" + reason, p["sha256"])
        result = _parse(await worker._complete(scope, prompt, current), patch)
        if evidence["managed"] != reason or not await current():
            return _manual("插件或检查结果已变化，请刷新后重新核对。")
        return result
    except (OSError, ValueError, KeyError, TypeError, RecursionError, RuntimeError):
        return _manual("暂时无法确认调整方式，请刷新审核列表后重试。")
