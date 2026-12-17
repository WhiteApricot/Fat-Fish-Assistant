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
            or ("routing" in data and any(key in row for key in ("files", "host", "aliases"))
                and data["routing"] != _routing(row))):
        return None
    return dict(data, id=ticket)


def _usage_summary(data):
    result = {k: data[k] for k in ("id", "status", "summary", "impact", "tests", "files")}
    usage = data.get("usage", [])
    if usage and all("input_tokens" in u and "output_tokens" in u for u in usage):
        total = sum(u["input_tokens"] + u["output_tokens"] + u.get("cache_read_input_tokens", 0)
                    + u.get("cache_creation_input_tokens", 0) for u in usage)
        result["summary"] += f"（模型回报 {len(usage)} 次请求，共 {total:,} Token）"
    return result


def state(instance, row):
    try:
        data = _load(instance, row)
        if data:
            return _usage_summary(data)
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


def _save(instance, row, data, previous, *, locked=False):
    from contextlib import nullcontext
    with (nullcontext() if locked else exclusive(instance, ".plugin-lock")):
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


def propose_source(instance, row, problem, *, directory=None, files=None, locked=False):
    """Prepare a version-bound audit; only run it after successful installation."""
    row = _resolve(instance, row["name"], row["sha256"])
    previous = state(instance, row)
    if previous and previous.get("status") in {"active", "source", "proposal"}:
        return None
    problem = _text(problem, 800)
    _check(instance, row)
    try:
        if directory is not None:
            sources, hooks = model.source_bundle_from(directory, row, files, problem)
        else:
            sources, hooks = model.source_bundle(instance, row, problem)
        if not hooks:
            return None
        data = dict(status="source", alias_audit=True,
                    summary="指令改名后，插件的帮助或回复文字仍可能显示旧指令。将自动核对相关源码片段，只检查提示文字。",
                    impact="", tests=[],
                    files=[key + "（入口文件或相关函数节选）" for key in sources],
                    problem=problem, source_hash=model.digest(sources))
    except (SyntaxError, OSError, ValueError, RecursionError):
        return None
    _save(instance, row, data, previous, locked=locked)
    return data


async def analyze_source(instance, row, data, previous):
    """Audit verified excerpts. Generated changes to handler behavior always need approval."""
    try:
        result = await _audit(instance, row, data, previous)
    except (OSError, TimeoutError, RuntimeError, ValueError, SyntaxError, RecursionError):
        # No repeated automatic calls on refresh. Keep a manual retry path.
        result = dict(data, summary="自动排查未完成，暂未更改插件。可稍后重试或缩小问题范围。")
    from fat_fish.external_platform.dsh_model_broker import market_usage
    result["usage"] = list(market_usage.get() or [])
    result["report_key"] = data.get("report_key")
    _save(instance, row, result, previous)
    return result


async def after_install(instance, name, digest):
    row = _resolve(instance, name, digest)
    if row.get("staged"):
        return
    data = _load(instance, row)
    if data and data["status"] == "source" and not data.get("attempted"):
        from fat_fish.external_platform.dsh_model_broker import market_usage
        token = market_usage.set([])
        try:
            await analyze_source(instance, row, dict(data, attempted=True), state(instance, row))
        finally:
            market_usage.reset(token)


def submit(instance, name, digest, problem):
    from fat_fish.external_platform.dsh_model_broker import market_usage
    token = market_usage.set([])
    try:
        return _submit(instance, name, digest, problem)
    finally:
        market_usage.reset(token)


def _submit(instance, name, digest, problem):
    from fat_fish.external_platform.dsh_model_broker import market_usage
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
    report_key = model.digest([model.TRIAGE, model.AUDIT, problem, name, listing,
                               sorted((k, r["sha256"]) for k, r in records.items())])
    for key, record in records.items():
        if (before[key] or {}).get("status") in {"existing", "native", "conflict"}:
            cached = _load(instance, record)
            if cached and cached.get("report_key") == report_key:
                return {"ok": True, "message": "已复用同一版本的分析，未再次调用模型。" + cached["summary"]}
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
    data.update(report_key=report_key, usage=list(market_usage.get() or []))
    if data["status"] == "source":
        try:
            sources, hooks = model.source_bundle(instance, row, problem)
            if not sources:
                raise ValueError("没有适合的入口")
            data.update(problem=problem, files=[key + "（入口文件或相关函数节选）" for key in sources],
                        source_hash=model.digest(sources))
        except (SyntaxError, OSError, ValueError, RecursionError):
            data.update(status="uncertain", summary="无法安全提取可核验的消息入口，未发送源码。请检查插件版本或联系作者。")
    if data["status"] == "source":
        data = asyncio.run(analyze_source(instance, row, dict(data, attempted=True), before[target]))
    else:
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
        if phase == "output" and expected != text:
            verify_case(phase, code, hooks[handler], expected, expected)
        changes.add(expected != text)
    if len(changes) != 2:
        raise ValueError("缺少变化或不变对照")
    return dict(handler=handler, phase=phase, code=code)


def _trial_batch(result, hooks, examples):
    """Validate all requested handlers together, including the actual affected replies."""
    from fat_fish.permissions.plugin_adapter import verify_case
    entries = result.get("adapters", [result])
    if not isinstance(entries, list) or not 1 <= len(entries) <= 16:
        raise ValueError("入口数量无效")
    plans = {}
    cases = {}
    for entry in entries:
        plan = _trial(entry, hooks)
        handler = plan["handler"]
        if handler in plans:
            raise ValueError("入口重复")
        plans[handler] = plan
        cases[handler] = entry["tests"]
    if examples:
        # A shared output transform can cover several declared locations. Only
        # bind it after independently replaying every literal at each location.
        required = {h for h, _, _ in examples}
        if not plans.keys() <= required or len(required) > 16 or any(
                plan["phase"] != "output" for plan in plans.values()):
            raise ValueError("未核实改名提示的实际回复入口")
        for handler in sorted(required):
            if handler not in plans:
                if len({p["code"] for p in plans.values()}) != 1:
                    raise ValueError("缺少对应入口的适配")
                first = next(iter(plans))
                plans[handler] = dict(plans[first], handler=handler)
                cases[handler] = cases[first]
            for h, original, expected in examples:
                if h == handler:
                    for text in (original, expected):
                        verify_case("output", plans[h]["code"], hooks[h], text, expected)
    if len(plans) == 1:
        handler, = plans
        return plans[handler], cases[handler]
    return {"adapters": list(plans.values())}, cases


def _recheck(data, row, sources, hooks):
    plan = data["adapter"]
    if "adapters" in plan:
        result = {"adapters": [dict(item, tests=data["cases"][item["handler"]]) for item in plan["adapters"]]}
    else:
        result = dict(plan, tests=data["cases"])
    examples = []
    if data.get("alias_audit"):
        from fat_fish_management.plugin_features import alias_reply_examples
        examples = alias_reply_examples(sources, hooks, row.get("aliases") or {})
        if not examples:
            raise ValueError("提示已改变")
    if _trial_batch(result, hooks, examples)[0] != plan:
        raise ValueError("需要重新核实适配范围")


async def _audit(instance, row, data, previous):
    sources, hooks = model.source_bundle(instance, row, data.get("problem", ""))
    if model.digest(sources) != data["source_hash"]:
        raise ValueError("源码已改变")

    async def current():
        return (_resolve(instance, row["name"], row["sha256"]) == row
                and state(instance, row) == previous)

    payload = dict(problem=data["problem"], hooks=hooks, sources=sources,
                   plugin=model.catalog(instance, {row["name"]: row})[0])
    examples = []
    if data.get("alias_audit"):
        from fat_fish_management.plugin_features import alias_reply_examples
        examples = alias_reply_examples(sources, hooks, row.get("aliases") or {})
        if not examples:
            return dict(status="uncertain", summary="发现旧指令，但无法核实是哪条回复。请在反馈中提供实际提示，暂未修改。",
                        impact="", tests=[], files=data["files"])
        payload["output_check"] = {
            "rule": "只能修复已改名的指令提示。必须覆盖以下所有实际回复入口。相同逻辑仅提交一个可共用的函数，宿主会逐一验证绑定。保持其余文字和其他指令不变。",
            "handlers": sorted({handler for handler, _, _ in examples})[:16],
        }
    for attempt in range(2):
        try:
            result = await model.ask(instance, "source-feedback", model.AUDIT, payload, current)
            answer = _result(result, "proposal")
            if answer["status"] == "proposal":
                adapter, cases = _trial_batch(result, hooks, examples)
                count = len(adapter.get("adapters", [adapter]))
                answer.update(problem=data["problem"], adapter=adapter, impact=_text(result["impact"]), cases=cases,
                              alias_audit=bool(examples), source_hash=data["source_hash"], files=data["files"],
                              tests=[f"已验证 {count} 个入口的变化和不变对照，尚未在真实聊天中运行。"])
                if len(json.dumps(answer, ensure_ascii=False).encode()) > 90000:
                    raise ValueError("方案过大")
                if examples:
                    checked = [text for _, text, _ in examples]
                    from fat_fish_management.plugin_features import command_tokens
                    tokens = {token for text in checked for token in command_tokens(text)}
                    pairs = [f"/{old} 改为 /{new}" for old, new in row["aliases"].items() if old in tokens]
                    answer["summary"] = "新插件已改用新指令，但部分提示仍指向旧指令。"
                    answer["impact"] = (f"批准后只调整 {count} 个回复入口的提示文字，已核对 {len(checked)} 条原提示。"
                                        + "、".join(pairs) + "。指令本身和权限不变。")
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
        from fat_fish.external_platform.dsh_model_broker import market_usage
        marker = market_usage.set([])
        try:
            result = asyncio.run(analyze_source(instance, row, data, previous))
        finally:
            market_usage.reset(marker)
        return {"ok": True, "message": result["summary"]}
    elif action == "apply" and data["status"] == "proposal":
        sources, hooks = model.source_bundle(instance, row, data.get("problem", ""))
        if model.digest(sources) != data["source_hash"]:
            raise ValueError("源码已改变")
        _recheck(data, row, sources, hooks)
        data["status"] = "active"
        message = ("已批准此版本的适配，仍需单独完成安装。" if row.get("staged")
                   else "已启用，后续消息生效。可随时撤销。")
    else:
        raise ValueError("当前阶段不支持此操作")
    _save(instance, row, data, previous)
    return {"ok": True, "message": message}
