"""Native LivingMemory settings backed by the active FFA recall configuration."""
import asyncio
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock

from .gateway_runtime import MEMORY_CONFIG


# The managed runtime requires positive limits. Bound page edits to avoid
# unbounded work or prompt growth from a single request.
_FIELDS = {
    "top_k": (5, 50, "单次召回条数", "每次最多返回的记忆条数，建议 3 至 10 条。"),
    "scope_limit": (3, 10, "单次检索范围数", "包含当前范围。设为 1 只查当前范围，增加上限不会授予新权限。"),
    "token_budget": (600, 8192, "记忆正文预算（字节）", "按 UTF-8 字节累计。预算不足时可能跳过整条记忆。"),
    "recall_parallel": (10, 32, "并发检索上限", "同时运行的检索请求数。达到上限后，新聊天会跳过自动召回。"),
}
_PATHS = {"recall_engine." + name: name for name in _FIELDS}
_LOCK = Lock()


def _check(page, bridge, session):
    if (not bridge or not session.username or session.scope.kind != "private"
            or page.bridge() is not bridge or bridge.runtime is not session.runtime
            or not session.runtime.ready or page.dashboard_scope() != (session.scope, session.reference)):
        raise PermissionError
    policy = session.runtime._policy(session.scope.namespace)
    if policy is not None and not policy["enabled"]:
        raise PermissionError


def _settings(page, path, session, data):
    if path not in {"config", "config/update"}:
        raise NotImplementedError
    with _LOCK:
        bridge = page.bridge()
        _check(page, bridge, session)
        runtime = session.runtime
        current = bridge.options()
        if not current:
            raise PermissionError
        if path == "config":
            fields = []
            for key, name in _PATHS.items():
                default, maximum, label, hint = _FIELDS[name]
                fields.append(dict(path=key, label=label, type="int", default=default,
                                   value=getattr(runtime, name), min=1, max=maximum, step=1,
                                   hint=f"{hint} 允许 1 至 {maximum}，保存后对所有会话立即生效。"))
            return dict(sections=[dict(key="recall_engine", title="肥鱼助手 · 全局记忆检索", fields=fields)],
                        adapter_ownership=[])

        values = data.get("values")
        if set(data) != {"values"} or not isinstance(values, dict) or not values:
            raise ValueError
        if values.keys() - _PATHS.keys():
            raise NotImplementedError
        changes = {}
        for key, value in values.items():
            name = _PATHS[key]
            if type(value) is not int or not 1 <= value <= _FIELDS[name][1]:
                raise ValueError
            changes[name] = value

        # Do not overwrite an offline edit or apply unrelated settings early.
        if current != bridge.settings:
            raise LookupError
        target = bridge.gateway.path.with_name(MEMORY_CONFIG)
        updated = {**current, **changes}
        stream = NamedTemporaryFile(dir=target.parent, mode="w", encoding="utf-8", delete=False)
        temp = Path(stream.name)
        try:
            with stream:
                json.dump(updated, stream, ensure_ascii=False, indent=2, allow_nan=False)
                stream.write("\n")
            _check(page, bridge, session)
            if bridge.options() != current:
                raise LookupError
            temp.replace(target)
            bridge.settings = updated
            for name, value in changes.items():
                setattr(runtime, name, value)
        finally:
            temp.unlink(missing_ok=True)
        return dict(message="saved", values=dict(values))


async def native_settings(page, path, session, data, params):
    return await asyncio.to_thread(_settings, page, path, session, data)
