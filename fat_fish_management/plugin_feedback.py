"""Version-bound feedback, optional source assessment and separate activation."""
import asyncio
import json
import secrets
import re

from fat_fish_management import plugin_diagnosis as model
from fat_fish_management.lifecycle_lock import exclusive
from fat_fish_management.plugin_inventory import atomic_json, identifier, inventory
from fat_fish_management.plugin_overlay import require_review


def _resolve(instance, name, digest):
    """Read only this package. A staged proposal never grants install permission."""
    from fat_fish_management.plugin_review import _request, _as_row
    installed = inventory(instance).get(identifier(name))
    if installed and installed["sha256"] == digest:
        return installed
    request = _request(instance, name, digest)
    return dict(_as_row(request["proposal"]), staged=True, features=request.get("features", []))


def _check(instance, row):
    if not row.get("staged"):
        require_review(instance, row)


def path_for(instance, name, digest):
    if not re.fullmatch("[a-f0-9]{64}", digest):
        raise ValueError("插件版本无效")
    return instance / "private" / f"plugin-feedback-{identifier(name)}-{digest}.json"


def _routing(row):
    return model.digest([row.get("host"), row.get("aliases") or {}])


def _load(instance, row):
    path = path_for(instance, row["name"], row["sha256"])
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 100000:
        return None
    data = json.loads(path.read_bytes())
    ticket = data.pop("id")
    if (ticket != model.digest(data) or data["plugin"] != row["name"]
            or data["sha256"] != row["sha256"]
            or ("routing" in data and "files" in row and data["routing"] != _routing(row))):
        return None
    return dict(data, id=ticket)


def state(instance, row):
    try:
        data = _load(instance, row)
        if data:
            return {k: data[k] for k in ("id", "status", "summary", "impact", "tests", "files")}
    except (ValueError, KeyError, TypeError, RecursionError, OSError):
        pass
    return None


def active_adapter(instance, row):
    if not row:
        return None
    try:
        data = _load(instance, row)
        if data and data["status"] == "active":
            return data["adapter"]
    except (ValueError, KeyError, TypeError, RecursionError, OSError):
        pass
    return None


def _save(instance, row, data, previous):
    with exclusive(instance, ".plugin-lock"):
        if _resolve(instance, row["name"], row["sha256"]) != row or state(instance, row) != previous:
            raise ValueError("审核期间安装状态或方案已改变")
        _check(instance, row)
        data.update(plugin=row["name"], sha256=row["sha256"], routing=_routing(row),
                    nonce=secrets.token_hex(12))
        data.pop("id", None)
        atomic_json(path_for(instance, row["name"], row["sha256"]), dict(data, id=model.digest(data)))


def _text(value, limit=500):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError("说明无法核实")
    return model.safe(value.strip())


def _result(result, allowed):
    if result.get("status") not in ("native", "conflict", "existing", "uncertain", allowed):
        raise ValueError("缺少有效结论")
    summary = _text(result.get("summary"))
    if result["status"] == "conflict":
        summary = "不建议安装或继续启用。" + summary
    return dict(status=result["status"], summary=summary, impact="", files=[], tests=[])


def submit(instance, name, digest, problem):
    problem = _text(problem, 800)
    records = {name: _resolve(instance, name, digest)} if name else inventory(instance)
    if name:
        _check(instance, records[name])
    elif digest or not records:
        raise ValueError("未找到可排查的市场插件")
    before = {key: state(instance, row) for key, row in records.items()}
    if name and (before[name] or {}).get("status") in {"active", "source", "proposal"}:
        raise ValueError("请先处理之前的方案")

    async def current():
        if name:
            return _resolve(instance, name, digest) == records[name]
        return inventory(instance) == records

    listing = model.catalog(instance, records)
    if len(json.dumps(listing, ensure_ascii=False)) > 11500:
        return {"ok": True, "message": "插件列表过大，请从列表中选择一个可能相关的插件后再排查。"}
    result = asyncio.run(model.ask(instance, "feedback", model.TRIAGE,
                                  dict(problem=problem, plugins=listing, target=name), current))
    target = name or result.get("plugin")
    if not name and not target:
        return {"ok": True, "message": _text(result.get("summary"))}
    if target not in records or (name and result.get("plugin") not in (None, "", name)):
        raise ValueError("无法确定涉及的插件")
    row = records[target]
    if (before[target] or {}).get("status") in {"active", "proposal", "source"}:
        return {"ok": True, "message": "已定位到插件，请先处理对应条目里的原方案。"}
    if not name and "applied" not in listing[0]:
        # Never request source from a compact index without checking existing plans.
        result = asyncio.run(model.ask(instance, "feedback", model.TRIAGE,
                                      dict(problem=problem, plugins=model.catalog(instance, {target: row}),
                                           target=target), current))
        if result.get("plugin") not in (None, "", target):
            raise ValueError("无法确定涉及的插件")
    data = _result(result, "source")
    if data["status"] == "source":
        try:
            sources, hooks = model.source_bundle(instance, row)
            if not hooks:
                raise ValueError("没有适合的入口")
            data.update(problem=problem, files=[key + "（入口文件或相关函数节选）" for key in sources],
                        source_hash=model.digest(sources))
        except (SyntaxError, OSError, ValueError, RecursionError):
            data.update(status="uncertain", summary="无法安全提取可核验的消息入口，未发送源码。请检查插件版本或联系作者。")
    _save(instance, row, data, before[target])
    from fat_fish_management.plugin_labels import enrich_labels
    item = {"plugin": target, "sha256": row["sha256"]}
    enrich_labels(instance, {} if row.get("staged") else records, [item])
    return {"ok": True, "message": item["display_name"] + " · " + data["summary"]}


def _trial(result, hooks):
    from fat_fish.permissions.plugin_adapter import verify_case, validate
    phase = result["phase"]
    handler = result["handler"]
    if handler not in hooks or phase not in ("input", "output", "guard"):
        raise ValueError("无法使用这个入口")
    if phase == "guard" and set(hooks[handler]) & {"command", "command_group"}:
        raise ValueError("不能跳过手动指令")
    code = _text(result["code"], 4096)
    validate(code)
    cases = result["tests"]
    if not isinstance(cases, list) or not 2 <= len(cases) <= 6:
        raise ValueError("缺少对照样本")
    changes = set()
    for case in cases:
        text, expected = case["input"], case["expected"]
        if not text or not all(isinstance(s, str) and len(s) <= 1000 for s in (text, expected)):
            raise ValueError("测试输入无效")
        verify_case(phase, code, hooks[handler], text, expected)
        changes.add(expected != text)
    if len(changes) != 2:
        raise ValueError("缺少变化或不变对照")
    return dict(handler=handler, phase=phase, code=code)


async def _audit(instance, row, data, previous):
    sources, hooks = model.source_bundle(instance, row)
    if model.digest(sources) != data["source_hash"]:
        raise ValueError("源码已改变")

    async def current():
        return (_resolve(instance, row["name"], row["sha256"]) == row
                and state(instance, row) == previous)

    payload = dict(problem=data["problem"], hooks=hooks, sources=sources,
                   plugin=model.catalog(instance, {row["name"]: row})[0])
    for attempt in range(2):
        try:
            result = await model.ask(instance, "source-feedback", model.AUDIT, payload, current)
            answer = _result(result, "proposal")
            if answer["status"] == "proposal":
                if (result.get("phase") == "guard" and payload["plugin"]["link_dialog"]
                        and not row.get("staged")):
                    from fat_fish_management.plugin_dialog import candidates
                    if result.get("handler") in candidates(instance, row):
                        return dict(status="existing", summary="请先在市场插件审核页核对链接智能分流。"
                                    "同一入口不能重复添加拦截规则。", impact="", tests=[], files=[])
                adapter = _trial(result, hooks)
                answer.update(adapter=adapter, impact=_text(result["impact"]), cases=result["tests"],
                              source_hash=data["source_hash"], files=data["files"],
                              tests=[f"已用 {len(result['tests'])} 条模拟消息验证变化和不变的情况，尚未在真实聊天中运行。"])
            return answer
        except (KeyError, TypeError, ValueError, SyntaxError, RecursionError):
            if attempt or not await current():
                raise ValueError("方案未通过隔离验证，未应用") from None
            payload["retry"] = "上次结果没有通过格式或行为验证，请检查函数范围、代码限制和对照预期，不能满足时返回 uncertain。"


def decide(instance, name, digest, token, action):
    row = _resolve(instance, name, digest)
    data = _load(instance, row)
    previous = state(instance, row)
    if not data or not previous or token != previous["id"] or data["id"] != token:
        raise ValueError("已失效")
    if action == "dismiss":
        with exclusive(instance, ".plugin-lock"):
            if _resolve(instance, name, digest) != row or state(instance, row) != previous:
                raise ValueError("已失效")
            path_for(instance, name, digest).unlink()
        return {"ok": True, "message": "已撤销适配。" if data["status"] == "active" else "已清除本次反馈。"}
    _check(instance, row)
    if action == "source" and data["status"] == "source":
        data = asyncio.run(_audit(instance, row, data, previous))
        message = "审核完成，尚未应用任何变更。"
    elif action == "apply" and data["status"] == "proposal":
        sources, hooks = model.source_bundle(instance, row)
        if model.digest(sources) != data["source_hash"]:
            raise ValueError("源码已改变")
        _trial(dict(data["adapter"], tests=data["cases"]), hooks)
        data["status"] = "active"
        message = ("已批准此版本的适配，仍需单独完成安装。" if row.get("staged")
                   else "已启用，后续消息生效。可随时撤销。")
    else:
        raise ValueError("当前阶段不支持此操作")
    _save(instance, row, data, previous)
    return {"ok": True, "message": message}
