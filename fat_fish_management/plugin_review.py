"""Local review of pinned proposals. Model output is advisory, never executable."""
import asyncio
from collections import Counter
import hashlib
import json
import re

from fat_fish_management import plugin_overlay as overlay
from fat_fish_management.lifecycle_lock import exclusive
from fat_fish_management.plugin_inventory import atomic_json, inventory, identifier

ADJUSTMENTS = {"command_conflict": "command_alias", "stale_receipt": "respect_native_name",
               "managed_storage": "data_directory", "managed_service": "service_guard"}


def needs_consent(p):
    return (p.get("adjustment") == "managed_service"
            or any(item["capability"] == "persona_write" for item in p["review"]))


def numbered(p):
    aliases = p.get("aliases")
    return bool(aliases) and p.get("adjustment") in ADJUSTMENTS and all(
        isinstance(old, str) and old.isidentifier() and isinstance(new, str)
        and re.fullmatch(re.escape(old) + r"[1-9][0-9]*", new)
        for old, new in aliases.items()
    ) and len(set(aliases.values())) == len(aliases)


def automatic_names(data):
    return data.get("numbered") is True and numbered(data["proposal"])


def verified_plan(data):
    reason = data["proposal"].get("adjustment")
    plan = data.get("adapter_plan") or {}
    return not reason or (reason in ADJUSTMENTS and plan.get("decision") == "adapt"
                          and plan.get("patches") == [ADJUSTMENTS[reason]])


SERVICE_NOTICE = ("独立面板仅供本机使用。端口被占用时跳过面板启动，不会关闭其他应用。"
                  "如需使用独立面板，请设置空闲端口并重载插件。")

CHECKS = {
    "persona_write": "可能创建、更改或删除人格，请核对学习范围与自动应用设置",
    "service_guard": "独立面板可能关闭占用端口的应用，需要限制其启动行为",
    "data_directory": "插件会在安装目录生成临时图片",
    "respect_native_name": "沿用已在 AstrBot 中设置的指令名称",
    "create_task": "异步任务，核对停用时能否清理",
    "add_job": "定时任务，核对触发时间和卸载行为",
    "send_message": "消息发送，核对目标与授权",
    "send_poke": "主动互动，核对接收者",
    "get_handlers_by_event_type": "读取宿主事件处理器",
    "get_group_member_info": "读取群成员资料",
    "get_group_msg_history": "读取群历史消息，核对范围、保存位置与删除方式",
    "local_set_provider": "插件内部切换配置，核对是否影响宿主",
    "local_send_message": "插件内部消息接口，核对接收方、外发数据和凭据",
    "add_llm_tools": "动态注册模型工具，检查工具名称和权限，默认不授权",
    "get_msg": "读取历史消息",
    "get_forward_msg": "读取转发内容",
    "native_dependency": "第三方原生依赖，需核对来源和运行平台",
}


def _path(instance, name):
    key = hashlib.sha256(identifier(name).encode()).hexdigest()
    return instance / "private" / f"market-request-{key}.json"


def remember(instance, row):
    proposal = overlay.draft(instance, row)
    path = _path(instance, row["name"])
    if path.exists() and json.loads(path.read_bytes()).get("proposal") == proposal:
        return
    atomic_json(path, {"proposal": proposal, "analysis": ""})


def _as_row(proposal):
    return {**proposal, "name": proposal["plugin"], "host": proposal["astrbot"]}


def _request(instance, name, digest):
    path = _path(instance, name)
    if not path.is_file() or path.is_symlink():
        raise ValueError("复核请求已失效")
    data = json.loads(path.read_bytes())
    p = data["proposal"]
    if (p["plugin"] != name or digest != p["sha256"] or not re.fullmatch("[a-f0-9]{64}", digest)
            or p != overlay.draft(instance, _as_row(p))):
        raise ValueError("插件或发行版本已改变，请重新安装以生成新请求")
    return data


def _record(p, status, analysis="", suggestion=""):
    checks = Counter(item["capability"] for item in p["review"])
    issues = [f"{CHECKS.get(k, '依赖包敏感调用' if k.startswith('dependency_') else '额外调用')} ({k} × {n})" for k, n in sorted(checks.items())]
    changes = [f"{a} → {b}" for a, b in sorted(p["aliases"].items())]
    if p.get("adjustment") == "managed_storage":
        changes.append("生成的临时图片将保存在这个插件自己的数据目录中。指令和图片内容不变。")
    elif p.get("adjustment") == "stale_receipt":
        changes.append("沿用你在 AstrBot 中改好的指令名称。新插件可以使用原先空出的指令。")
    elif p.get("adjustment") == "managed_service":
        changes.append(SERVICE_NOTICE)
    return dict(plugin=p["plugin"], sha256=p["sha256"], status=status, issues=issues,
                capabilities=sorted(checks), suggestion=suggestion if _valid_text(suggestion) else "",
                analysis=analysis, permissions=["复核不增加会话、管理员、工具或外发授权"],
                adaptations=changes, requires_alias_verification=bool(p["aliases"]),
                can_analyze=status != "installed", can_approve=status == "pending",
                can_revoke=status in ("approved", "installed"))


def _tools_file(instance):
    return instance / "private/plugin-owner-tools.json"


def _granted(instance):
    try:
        data = json.loads(_tools_file(instance).read_bytes())
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError("工具授权格式错误")
    return data


def clear_tools(instance, name):
    grants = _granted(instance)
    if name in grants:
        del grants[name]
        atomic_json(_tools_file(instance), grants)


def required_reviews(instance, release):
    """Check target approvals without changing the running release or its receipts."""
    target = hashlib.sha256((release / "payload-manifest.json").read_bytes()).hexdigest()
    missing = []
    for name, row in inventory(instance).items():
        if not (row.get("review") or row.get("aliases")):
            continue
        proposal = {**overlay.draft(instance, row), "release": target}
        path = overlay.approval_path(instance, row)
        try:
            if not path.is_symlink() and json.loads(path.read_bytes()) == proposal:
                continue
        except (OSError, ValueError, RecursionError):
            pass
        missing.append(name)
    return sorted(missing)


def reviews(instance):
    result = []
    records = inventory(instance)
    analyses = {}
    granted = _granted(instance)
    for path in sorted((instance / "private").glob("market-request-*.json")):
        try:
            if path.is_symlink():
                continue
            p = json.loads(path.read_bytes())["proposal"]
            name = p["plugin"]
            data = _request(instance, name, p["sha256"])
            if data["proposal"] != p or path != _path(instance, name):
                continue
            if records.get(name, {}).get("sha256") == p["sha256"]:
                analyses[name] = data
                continue
            try:
                overlay.require_review(instance, _as_row(p))
                status = "approved"
            except ValueError:
                status = "pending"
            item = _record(p, status, data["analysis"], data.get("suggestion"))
            if automatic_names(data):
                item["requires_alias_verification"] = False
            if not verified_plan(data):
                item.update(can_approve=False, analysis="尚未取得兼容方案，请在市场重新发起安装。")
            result.append(item)
        except (OSError, TypeError, KeyError, ValueError):
            continue
    for name, row in records.items():
        proposal = overlay.draft(instance, row)
        try:
            overlay.require_review(instance, row)
        except (OSError, ValueError, RecursionError):
            data = analyses.get(name, {})
            fresh = data.get("proposal") == proposal and verified_plan(data)
            note = (data["analysis"] if fresh else "插件文件仍在，但当前版本缺少有效批准。请从市场重新发起安装并复核。")
            item = _record(proposal, "pending", note, data.get("suggestion") if fresh else "")
            item.update(can_analyze=fresh, can_approve=fresh, can_revoke=True)
            if fresh and automatic_names(data):
                item["requires_alias_verification"] = False
            result.append(item)
            continue
        data = analyses.get(name, {})
        if data.get("proposal") != proposal:
            data = {}
        item = _record(proposal, "installed", data.get("analysis", ""), data.get("suggestion"))
        item.update(tools=row.get("tools", []), owner_tools=granted.get(name) == row["sha256"])
        result.append(item)
    from fat_fish_management.plugin_labels import enrich_labels
    enrich_labels(instance, records, result)
    return result


def _valid_text(value):
    return (isinstance(value, str) and len(value) <= 300 and value.isprintable()
            and bool(re.search(r"[\u4e00-\u9fff]", value))
            and not re.search(r"://|www\.|[<>{}\x60]", value, re.I))


def _parse_decision(text):
    def unique_fields(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("重复字段")
        return result

    invalid = "DeepSeek Harness 未返回有效的审核结论，请人工核对"
    if not isinstance(text, str) or len(text) > 4096:
        raise ValueError(invalid)
    try:
        value = json.loads(text, object_pairs_hook=unique_fields)
    except (ValueError, RecursionError):
        raise ValueError(invalid) from None
    if (not isinstance(value, dict) or set(value) - {"suggestion"} != {"decision", "summary"}
            or value["decision"] not in ("allow", "manual", "deny")):
        raise ValueError(invalid)
    for key in ("summary", "suggestion"):
        if key in value:
            if not _valid_text(value[key]):
                raise ValueError(invalid)
            value[key] = value[key].strip()
    return value


async def analyze_decision(instance, p):
    """Assess capabilities alone. Never grant permissions or execute model output."""
    from fat_fish.external_platform.dsh_launcher import configured_dsh, SessionScope

    async def current():
        return _request(instance, p["plugin"], p["sha256"])["proposal"] == p

    if not await current():
        raise ValueError("审核内容已变化，请重新检查")
    worker = configured_dsh(scratch_root=instance / "private")
    if worker is None:
        raise ValueError("未启用 DeepSeek Harness")
    capabilities = {i["capability"] if i["capability"] in CHECKS else "other" for i in p["review"]}
    meanings = {
        "get_forward_msg": "只表示读取合并转发的内容，不能由此推断插件会向外转发。",
        "get_msg": "表示读取消息，无法确定是否为私聊。",
        "send_message": "表示可发送消息，无法据此确定对象和内容。",
    }
    facts = {"代码中出现的能力": {key: meanings.get(key, CHECKS.get(key, "未知")) for key in sorted(capabilities)},
             "命令冲突数": len(p["aliases"])}
    if p.get("adjustment") == "managed_storage":
        facts["已验证的适配范围"] = "只将生成的临时图片放进插件自己的数据目录，未新增其他读写或外发权限"
    elif p.get("adjustment") == "stale_receipt":
        facts["已验证的适配范围"] = "已有指令已由用户改名，沿用当前名称，不再占用旧名称"
    elif p.get("adjustment") == "managed_service":
        facts["需用户确认的变化"] = SERVICE_NOTICE
    if "persona_write" in capabilities:
        facts["需核对的权限"] = "可能直接更改或删除人格，请提醒用户检查学习范围和自动应用设置。"
    if numbered(p):
        facts["指令处理"] = "重名已用数字后缀解决，原有指令和权限不变。"
    prompt = (
        "你负责独立评估 AstrBot 插件的安装风险。只根据末尾的代码检查判断。"
        "禁止推断实际消息数量或发生频率。只讨论资料中出现的能力。"
        "只返回一个 JSON 对象，包含 decision、summary 和 suggestion。decision 取 allow、manual 或 deny。"
        "summary 用一两句中文向普通用户说明确定的能力和影响，指出哪些情况仍不清楚，不超过120字。"
        "suggestion 用不超过300字中文提出具体可行的解决办法和验证步骤，可提出新的适配思路。"
        "区分可立即采取的操作和需要开发的建议。不要虚构已有设置或承诺建议已生效。"
        "不要使用技术术语、代码、网址、换行或 Markdown。不要执行操作、调用工具或声称测试过、已安装或绝对安全。"
        "allow 表示已有信息显示风险低，可在现有权限内继续安装，不得将未列出的功能写入结论。"
        "manual 表示风险需要用户判断，例如可能读取私聊、主动发消息且范围不清、存在未知调用或信息不足。"
        "deny 仅用于明确存在严重风险的情形。不要把能力本身当作恶意证据。"
        "已解决的重名无需再确认。只评估剩下的调用和影响，不要将没有冲突当作安全依据。"
        "资料：" + json.dumps(facts, ensure_ascii=False)
    )
    scope = SessionScope("market", "local", "review", p["sha256"])
    result = _parse_decision(await worker._complete(scope, prompt, current))
    if not await current():
        raise ValueError("审核内容已变化，请重新检查")
    if needs_consent(p):
        return {**result, "decision": "manual" if result["decision"] == "allow" else result["decision"]}
    if (p["aliases"] and not numbered(p)) or not capabilities or "other" in capabilities:
        reason = ("有指令重名，请先核对原来的指令和新名称。" if p["aliases"]
                  else "现有检查信息不足，请先核对插件会执行的操作。")
        return {**result, "decision": "manual", "summary": reason + result["summary"]}
    return result


async def advise(instance, p):
    return (await analyze_decision(instance, p))["summary"]


def action(instance, command, name, digest, alias_verified=False):
    from fat_fish_management import plugin_transaction
    if command == "plugin-reviews":
        return {"reviews": reviews(instance)}
    identifier(name)
    if not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest):
        raise ValueError("缺少有效的插件摘要")
    if command in {"plugin-tools-on", "plugin-tools-off"}:
        with exclusive(instance, ".plugin-lock"):
            row = inventory(instance).get(name)
            if not row or row["sha256"] != digest or not row.get("tools"):
                raise ValueError("插件版本不符或未声明工具")
            if command == "plugin-tools-off":
                clear_tools(instance, name)
                return {"ok": True, "message": "已撤回主人私聊的额外工具授权。"}
            overlay.require_review(instance, row)
            atomic_json(_tools_file(instance), {**_granted(instance), name: digest})
            return {"ok": True, "message": "仅为主人私聊启用已核验版本的工具，原生会话开关仍然生效。"}
    if command == "plugin-analyze":
        original = _request(instance, name, digest)
        recommendation = asyncio.run(analyze_decision(instance, original["proposal"]))
    if command == "plugin-revoke":
        from fat_fish_management.manage import process
        with exclusive(instance, ".start-lock"), exclusive(instance), exclusive(instance, ".plugin-lock"):
            installed = inventory(instance).get(name)
            if installed and installed["sha256"] == digest:
                if process(instance) or (instance / "private/RUNNING").exists():
                    raise ValueError("请先停止实例并核对已安装插件摘要")
                plugin_transaction.quarantine(instance, name)
                overlay.approval_path(instance, installed).unlink(missing_ok=True)
            else:
                request = _request(instance, name, digest)
                overlay.approval_path(instance, _as_row(request["proposal"])).unlink(missing_ok=True)
            path = _path(instance, name)
            if path.exists() and json.loads(path.read_bytes())["proposal"]["sha256"] == digest:
                path.unlink()
        return {"ok": True, "message": "已撤销，保留插件数据。"}
    with exclusive(instance, ".plugin-lock"):
        data = _request(instance, name, digest)
        p = data["proposal"]
        if command == "plugin-analyze":
            if p != original["proposal"]:
                raise ValueError("提案已变化")
            atomic_json(_path(instance, name), {**data, "analysis": recommendation["summary"],
                                                "suggestion": recommendation.get("suggestion", "")})
            return {"ok": True, "message": "分析完成，未更改任何插件或权限。"}
        if command != "plugin-approve":
            raise ValueError("操作无效")
        if not verified_plan(data):
            raise ValueError("请在市场重新发起安装，先完成适配方案检查")
        evidence = None
        if p["aliases"] and not automatic_names(data):
            if alias_verified is not True:
                raise ValueError("命令别名须先完成复现、设置、隔离、组合与权限核验")
            evidence = dict(proposal=p, reproduced=True, native_settings_insufficient=True,
                            isolated_pass=True, combined_pass=True, permissions_unchanged=True)
        overlay.approve(instance, _as_row(p), digest, evidence)
        atomic_json(_path(instance, name), {**data, "alias_attestation": evidence})
        from fat_fish_management import plugin_resume
        request = plugin_resume.enqueue(instance, p)
    return {"ok": True, "message": plugin_resume.result(request)}
