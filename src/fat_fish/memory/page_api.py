"""AstrBot's native plugin request boundary, never the unmanaged LivingMemory engine."""
import asyncio
from dataclasses import dataclass, field
import secrets
import time

from .experience import sensitive_information
from .page_queries import BOT_CHANNEL, PRIVATE_CHANNEL, enabled_groups, job_status, publications
from .runtime import Scope, SourceEvent, _key

PREFIX = "/astrbot_plugin_livingmemory/page/"
READS = {"prompts", "prompts/detail", "prompts/default", "external/status", "external/health",
         "traces", "traces/stats", "traces/<trace_id>", "stats", "channels", "memories", "memories/detail", "config", "graph/overview",
         "memories/<memory_id>/lineage"}
EXTRA = ("session", "jobs", "cards/repair", "memories/create")
RESTRICTIONS = {
    "adapters": "平台归属由肥鱼助手的账号绑定管理，不能自动合并。",
    "usage": "上游用量是全局计数，无法按私聊授权隔离。",
    "traces": "上游追踪包含其他会话，请用检索测试查看当前命中。",
    "backups": "原生备份缺少治理库与授权记录，请使用整机备份。",
    "prompts": "仅可管理实际启用的事实提取提示。",
    "config": "设置页仅开放检索参数。修改模型和索引需先备份并离线重建。",
    "consolidation": "原生整理不能保留受管证据和操作收据。",
    "profiles": "仅支持当前主人私聊中有可核验证据的档案。",
    "external": "独立外部接口未绑定聊天身份，已关闭。",
    "memories/update": "此处仅可更正普通记忆正文。记忆卡需从原来源更新，请保留其他字段。",
    "memories/import": "原始导入无法验证来源及所属身份，请逐条新增个人事实。",
    "memories/export": "仅导出当前页的脱敏清单，省略正文、来源地址与内部编号。",
    "memories/resummarize": "摘要需重新读取来源才能修订。",
    "memories/batch-update": "批量覆盖会丢失各条来源，请逐条更正。",
}


@dataclass
class Session:
    username: str
    challenge: str
    deadline: float
    runtime: object = None
    scope: Scope | None = None
    reference: str = ""
    deletion: tuple | None = None
    traces: dict = field(default_factory=dict)
    seen: dict = field(default_factory=dict)


class ManagedPage:
    def __init__(self, plugin, routes):
        self.plugin = plugin
        self.routes = routes
        self.handlers = set()
        self.sessions = {}

    def register_routes(self):
        if self.handlers:
            return
        context = self.plugin.context
        for suffix, _, methods, description in self.routes:
            handler = self._handler(suffix)
            self.handlers.add(handler)
            context.register_web_api(PREFIX + suffix, handler, methods, description)
            # The native SDK cannot attach custom headers. Keep credentials out of URLs.
            if suffix in READS:
                context.register_web_api(PREFIX + suffix, handler, ["POST"], description)
        for suffix in EXTRA:
            handler = self._handler(suffix)
            self.handlers.add(handler)
            context.register_web_api(PREFIX + suffix, handler, ["POST"], "肥鱼助手 · 私聊记忆")

    def close(self):
        self.sessions.clear()
        routes = self.plugin.context.registered_web_apis
        routes[:] = [entry for entry in routes if entry[1] not in self.handlers]
        self.handlers.clear()

    def _handler(self, suffix):
        async def handle(**params):
            from astrbot.api.web import request
            try:
                body = {}
                if request.method in {"POST", "PUT", "PATCH"}:
                    if len(await request.body()) > 16384:
                        raise ValueError
                    body = await request.json()
                    if not isinstance(body, dict):
                        raise ValueError
                if request.method == "GET" and hasattr(request, "query"):
                    body = {k: request.query.get(k) for k in request.query.keys()}
                if suffix == "session" or "session" in body:
                    result = await self.dispatch(suffix, request.username, body, **params)
                else:
                    result = await self.dispatch_native(suffix, request.username, body, **params)
                return {"status": "ok", "data": result}
            except PermissionError:
                code, text = "forbidden", "请核对 AstrBot 登录、主人绑定和记忆开关。"
            except ValueError:
                code, text = "invalid", "请核对输入，避免敏感信息、引用或空内容。"
            except LookupError:
                code, text = "conflict", "记忆已变更或正在处理，请刷新后重试。"
            except NotImplementedError:
                code = "restricted"
                text = RESTRICTIONS.get(suffix) or RESTRICTIONS.get(suffix.split("/")[0], "受管模式未开放此操作。")
            except Exception:
                code, text = "not_ready", "记忆服务暂时不可用，请检查运行状态。"
            return {"status": "error", "code": code, "message": text}
        return handle

    def dashboard_scope(self):
        bridge = self.bridge()
        if not bridge or not getattr(bridge, "gateway", None):
            raise PermissionError
        return bridge.dashboard_scope()

    async def dispatch_native(self, path, username, data, **params):
        from .native_page import native_result
        if not username:
            raise PermissionError
        if path == "readiness":
            return await self.dispatch(path, username, {})
        bridge = self.bridge()
        runtime = getattr(bridge, "runtime", None)
        if not runtime or not runtime.ready or not await asyncio.to_thread(bridge.options):
            raise RuntimeError
        scope, ref = await asyncio.to_thread(self.dashboard_scope)
        if scope.kind != "private" or not await runtime.enabled(scope):
            raise PermissionError
        token = ("dashboard", username)
        now = time.monotonic()
        session = self.sessions.get(token)
        if (not session or session.scope != scope or session.runtime is not runtime
                or session.reference != ref or session.deadline <= now):
            session = Session(username, "", now + 600, runtime, scope, ref)
            self.sessions[token] = session
        session.deadline = now + 600
        if path == "profiles" or path.startswith("profiles/"):
            from .native_profiles import native_profiles
            result = await native_profiles(self, path, session, data, params)
        elif path == "config" or path.startswith("config/"):
            from .native_settings import native_settings
            result = await native_settings(self, path, session, data, params)
        elif path == "prompts" or path.startswith("prompts/"):
            from .native_prompts import prompts
            result = await asyncio.to_thread(prompts, runtime, path, data)
        else:
            get_scopes = getattr(bridge, "reading_scopes", None)
            scopes = await asyncio.to_thread(get_scopes, scope) if get_scopes else ()
            get_groups = getattr(bridge, "dashboard_groups", None)
            grouped = path in {"stats", "channels", "memories/detail", "memories/<memory_id>/lineage",
                               "traces", "traces/stats", "traces/<trace_id>"}
            filterable = path in {"memories", "graph/overview", "graph/query", "recall/test"}
            channel = str(data.get("session_id") or "").strip()
            groups = {}
            if get_groups and (grouped or (filterable and channel not in (PRIVATE_CHANNEL, BOT_CHANNEL))):
                groups = await asyncio.to_thread(enabled_groups, runtime, scope, await get_groups())
                if filterable and channel:
                    groups = {target: info for target, info in groups.items() if info[0] == channel}
            result = await native_result(self, path, session, data, params, reading_scopes=scopes, groups=groups)
            if groups:
                current = await asyncio.to_thread(enabled_groups, runtime, scope, await get_groups())
                if any(current.get(target) != info for target, info in groups.items()):
                    raise PermissionError
            if scopes and scopes != await asyncio.to_thread(get_scopes, scope):
                raise PermissionError
        if (self.sessions.get(token) is not session or not await runtime.enabled(scope)
                or (scope, ref) != await asyncio.to_thread(self.dashboard_scope)):
            raise PermissionError
        return result

    def approve(self, challenge, runtime, scope, reference):
        for session in self.sessions.values():
            if (scope.kind == "private" and reference and challenge and session.challenge == challenge
                    and session.deadline > time.monotonic() and not session.scope):
                session.runtime, session.scope, session.reference = runtime, scope, reference
                session.challenge = ""
                session.deadline = time.monotonic() + 600
                return True
        return False

    def bridge(self):
        core = self.plugin.context.get_registered_star("fat_fish_core")
        return getattr(core.star_cls, "memory_bridge", None) if core and core.activated else None

    async def dispatch(self, path, username, data, **params):
        if not username:
            raise PermissionError
        bridge = self.bridge()
        runtime = getattr(bridge, "runtime", None)
        enabled = bridge and await asyncio.to_thread(bridge.options)
        ready = bool(enabled and runtime and runtime.ready)
        if path == "readiness":
            state = "ready" if ready else "disabled" if bridge and not enabled else "unavailable"
            return dict(ready=ready, state=state, restrictions=RESTRICTIONS)
        if not ready:
            raise RuntimeError
        now = time.monotonic()
        self.sessions = {k: v for k, v in self.sessions.items() if v.deadline > now}
        token = data.get("session")
        if path == "session" and not token:
            if len(self.sessions) >= 128:
                raise RuntimeError
            token = secrets.token_urlsafe(32)
            challenge = secrets.token_hex(8)
            self.sessions[token] = Session(username, challenge, now + 90)
            return dict(session=token, challenge=challenge)
        session = self.sessions.get(token)
        if not session or session.username != username:
            raise PermissionError
        if path == "session" and data.get("close") is True:
            del self.sessions[token]
            return dict(closed=True)
        scope = session.scope
        if (not scope or session.runtime is not runtime or not await runtime.enabled(scope)
                or not await asyncio.to_thread(runtime._source_allowed, session.reference, scope.owner)):
            raise PermissionError
        result = await self._execute(path, session, data, params)
        if (not await asyncio.to_thread(runtime._source_allowed, session.reference, scope.owner)
                or session.deadline <= time.monotonic() or self.sessions.get(token) is not session
                or not await runtime.enabled(scope)):
            raise PermissionError
        return result

    async def _execute(self, path, session, data, params, *, channels=None):
        from .gateway_runtime import _REPORTED

        runtime, scope = session.runtime, session.scope
        if path == "session":
            return dict(remaining=int(session.deadline - time.monotonic()))
        if path in {"external/status", "external/health"}:
            return dict(enabled=False, reason=RESTRICTIONS["external"])
        if path in {"prompts", "prompts/detail", "prompts/default"}:
            from .living_memory_adapter import EXTRACTION_PROMPT
            return dict(name="extraction", readonly=True, content=EXTRACTION_PROMPT)
        if path == "config":
            return dict(top_k=runtime.top_k, token_budget=runtime.token_budget, cards=runtime.allow_cards)
        if path == "channels":
            return dict(channels=["我的私聊"])
        if path == "jobs":
            return dict(state=await asyncio.to_thread(job_status, runtime, scope, data["operation"]))
        query = str(data.get("query", "")).strip()[:256]
        if path == "recall/test":
            if not query:
                raise ValueError
            hits = []
            selected = str(data.get("session_id") or "").strip() if channels else ""
            for target, name in (channels or {scope: PRIVATE_CHANNEL}).items():
                if selected and selected != name:
                    continue
                batch = await runtime.recall(query, (target,), require_keywords=True)
                hits.extend(hit for hit in batch if hit.scope == target.namespace
                            and (name != BOT_CHANNEL or hit.source_kind == "content_read"))
                if len(hits) >= 50:
                    hits = hits[:50]
                    break
            if not await runtime.evidence_active(hits):
                raise PermissionError
            trace = secrets.token_hex(12)
            if len(session.traces) >= 10:
                session.traces.pop(next(iter(session.traces)))
            session.traces[trace] = tuple(hits)
            names = {target.namespace: name for target, name in (channels or {}).items()}
            return dict(trace=trace, items=[dict(id=h.memory_id, kind=h.source_kind, text=h.text,
                                                channel=names.get(h.scope)) for h in hits])
        if path in {"traces", "traces/stats", "traces/<trace_id>"}:
            active = {}
            allowed = {s.namespace for s in (channels or {scope: PRIVATE_CHANNEL})}
            for trace, hits in list(session.traces.items()):
                if all(h.scope in allowed for h in hits) and await runtime.evidence_active(hits):
                    active[trace] = hits
                else:
                    session.traces.pop(trace, None)
            if path == "traces/stats":
                return dict(searches=len(active), hits=sum(map(len, active.values())))
            if path == "traces":
                return dict(items=[dict(id=k, count=len(v)) for k, v in active.items()])
            hits = active.get(params.get("trace_id"))
            if hits is None:
                raise PermissionError
            return dict(items=[dict(id=h.memory_id, kind=h.source_kind, text=h.text) for h in hits])
        if path in {"memories", "stats", "graph/query", "graph/overview", "memories/export"}:
            rows = await asyncio.to_thread(publications, runtime, scope, query=query,
                                           cards=data.get("cards") is True)
            if path == "stats":
                return dict(total=len(rows), cards=sum("card" in r for r in rows))
            page = max(1, int(data.get("page", 1)))
            items = rows[(page-1)*20:page*20]
            if path == "memories/export":
                return dict(schema=1, page=page, total=len(rows), items=[
                    dict(kind=r["kind"], direct=r["direct"], length=len(r["text"]),
                         version=r.get("card", {}).get("version")) for r in items])
            if path.startswith("graph"):
                return dict(nodes=items, edges=[(a["id"], b["id"]) for i, a in enumerate(items)
                            for b in items[i+1:] if a["operation"] == b["operation"]])
            return dict(items=items, page=page, total=len(rows))
        if path not in {"memories/detail", "memories/<memory_id>/lineage", "memories/update",
                        "memories/batch-delete", "cards/repair", "memories/create"}:
            raise NotImplementedError
        if path == "memories/batch-delete":
            selection = data.get("targets", [data])
            if (not isinstance(selection, list) or not 1 <= len(selection) <= 20
                    or "ids" in data or not all(isinstance(r, dict) for r in selection)):
                raise ValueError
            targets = tuple((r.get("id"), r.get("operation")) for r in selection)
            if len(set(targets)) != len(targets):
                raise ValueError
            revision = selection[0].get("revision")
            if not data.get("confirmation"):
                rows = await asyncio.to_thread(publications, runtime, scope)
                valid = {(r["id"], r["operation"]):r for r in rows if r["revision"] == revision}
                if any(t not in valid for t in targets) or any(r.get("revision") != revision for r in selection):
                    raise LookupError
                challenge = secrets.token_urlsafe(24)
                session.deletion = (challenge, targets, revision, time.monotonic()+90)
                return dict(confirmation=challenge, text="\n".join(valid[t]["text"] for t in targets))
            preview, session.deletion = session.deletion, None
            if (not preview or preview[:3] != (data["confirmation"], targets, revision)
                    or preview[3] <= time.monotonic()):
                raise PermissionError
            if not await runtime.erase_publications(scope, targets, revision):
                raise LookupError
            return dict(blocked=True, count=len(targets))
        ident = params.get("memory_id") or data.get("id")
        if path != "memories/create":
            if not isinstance(ident, str) or not ident:
                raise ValueError
            rows = await asyncio.to_thread(publications, runtime, scope, memory=ident)
            if not rows:
                raise LookupError
            item, = rows
            if path in {"memories/detail", "memories/<memory_id>/lineage"}:
                return item
            revision = item["revision"]
            if data.get("revision") != revision or data.get("operation") != item["operation"]:
                raise LookupError
            if path == "cards/repair":
                if "card" not in item or not runtime.request_card_repair(scope, item["card"]["id"]):
                    raise RuntimeError
                return dict(queued=True)
            if "card" in item:
                raise NotImplementedError
        if not isinstance(data.get("text"), str):
            raise ValueError
        text = data["text"].strip()
        if not text or len(text) > 1500 or _REPORTED.search(text) or sensitive_information(text):
            raise ValueError
        if path == "memories/create":
            ident = None
        event_id = _key("dashboard", session.reference, path, ident, text)
        event = SourceEvent(event_id, scope, text, scope.owner, role="confirmed", occurred_at=time.time(),
                            authorization_ref=session.reference, source_ref=event_id,
                            source_kind="chat" if path == "memories/update" else "explicit_fact")
        if path == "memories/update":
            status = await runtime.correct(scope, ident, event, expected_revision=revision)
        else:
            status = await runtime.submit(event)
        if status not in {"accepted", "duplicate"}:
            raise LookupError
        return dict(status=status, operation=_key(scope.namespace, event_id, runtime.cutover_at))
