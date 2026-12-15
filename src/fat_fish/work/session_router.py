"""Scope-preserving selection of Worker-backed app sessions."""
import asyncio
import hashlib
import json
import re
from .project_intent import workspace_alias
from datetime import datetime

from .presentation import evidence_text
from .task_numbers import resolve_number, choose_number, TaskNumberError


class SessionChoiceError(ValueError):
    pass


_NAMED_AGENT = re.compile(r"(?<![A-Za-z0-9_-])(codex|dsh)(?![A-Za-z0-9_-])", re.IGNORECASE)
_NAMED_AGENT_REQUEST = re.compile(r"(?:让|叫|交给|使用|请用|用|通过)\s*" + _NAMED_AGENT.pattern, re.IGNORECASE)
_AGENT_EFFORTS = {
    "极低": "minimal", "低": "low", "中": "medium", "中等": "medium", "高": "high", "极高": "xhigh",
}
_EFFORT_VALUE = r"(?<![A-Za-z])(?:minimal|low|medium|high|xhigh|none|off|极低|低|中等|中|极高|高)(?![A-Za-z])"
_EFFORT_KIND = r"(?:思考|推理)强度"
_EFFORT_REQUEST = re.compile(
    rf"({_EFFORT_VALUE})\s*(?:的|档)?\s*{_EFFORT_KIND}|"
    rf"{_EFFORT_KIND}\s*(?:设为|设成|改为|调到|使用|用|为|[:：])?\s*({_EFFORT_VALUE})", re.IGNORECASE,
)
_DESKTOP_TASK = re.compile(
    r"^(?:请|麻烦)?\s*(?:用|使用|让)\s*(codex|dsh)\s*(?:桌面应用|桌面端|原生应用|app)\s*"
    r"在\s*([a-z0-9_-]{1,80})\s*工作区\s*(?:新开|新建|创建)(?:一个|一项)?任务[，,。:：\s]+(.+)$",
    re.I | re.S,
)


def desktop_task(text):
    return _DESKTOP_TASK.fullmatch(text.strip())


_NEW_AGENT_SESSION = re.compile(r"(?:新开|另开|另起|新建|开启|创建|单独开|重新开|开(?:启|始)?(?:一|另)个)\s*(?:一个|个)?\s*(?:新(?:的)?)?(?:会话|对话)")
_SAME_AGENT_SESSION = re.compile(
    r"(?:原|同一(?:个)?|刚才(?:那个)?|之前(?:那个)?|上一(?:个|轮))(?:的)?\s*(?:(?:Codex|DSH)\s*)?(?:会话|对话)|"
    r"(?:续聊|接续|继续).{0,12}(?:原会话|同(?:一个|一)会话)|(?:复述|沿用|接着).{0,12}(?:上一轮|上一次|刚才)",
    re.IGNORECASE,
)


_SUMMARY = re.compile(
    r"(?:引用|参考|附带|带上)\s*(?:上次|上一次|之前|刚才|原|这条|该|任务|回执)[^，。！？\n]{0,80}"
    r"(?:结果|摘要|回答|回复|回执)|(?:引用|参考)这?条?回执"
)
_TASK_REF = re.compile(r"任务(?:编号|号|ID)?\s*[:：#]?\s*([a-z0-9_-]+)", re.I)


def _quoted_tasks(service, message, records, lookup=None):
    matches = set()
    lookup = lookup or getattr(service, "outbound_receipt_id", None)
    for ident, (row, _) in records.items():
        if json.loads(row["origin"]).get("native_message_id") == message.reply_to:
            matches.add(ident)
        if not lookup or "seq" not in row:
            continue
        receipt = f"{ident}:{row['seq']}"
        persona = f"work-agent-persona:{receipt}"
        keys = [f"work-agent-text:{receipt}", f"work-edit-summary:{receipt}", persona, f"work-agent-report:{receipt}"]
        keys.extend(f"{persona}:{index}" for index in range(1, 6))
        if any(lookup(message.conversation, hashlib.sha256(key.encode()).hexdigest()) == message.reply_to
               for key in keys):
            matches.add(ident)
    return matches


def _specific_matches(choices, text):
    """Match explicit filenames or distinctive names, never generic continuation words."""
    def tokens(value):
        return set(re.findall(r"[a-z][a-z0-9_-]*[.][a-z0-9]+|[a-z][a-z0-9_-]{3,}", value.casefold())) - {
            "dsh", "codex", "high", "medium", "minimal", "xhigh", "continue", "please", "check",
        }
    clues = tokens(text)
    matches = []
    for item in choices:
        goal = item[1].get("goal", "")
        if goal and (goal in text or clues.intersection(tokens(goal))):
            matches.append(item)
    return matches


def _workspace_mentioned(alias, text):
    return bool(isinstance(alias, str) and alias
                and re.search(r"(?<![A-Za-z0-9_-])" + re.escape(alias) + r"(?![A-Za-z0-9_-])", text, re.IGNORECASE))


async def choose_session(service, requester, message, params, *, original_text=None, receipt_lookup=None):
    new = params.pop("new", False)
    resume_requested = params.pop("resume_requested", False)
    source = params.get("resume_task_id")
    named_engine = None
    engines = set()
    if original_text:
        desktop = desktop_task(original_text)
        if desktop and not params.get("edit_workspace"):
            goal = desktop[3].strip()
            if not 0 < len(goal) <= 1200 or "\x00" in goal:
                raise SessionChoiceError("任务内容需为 1 到 1,200 个字符，且不得包含空字符。")
            params.update(engine=desktop[1].lower(), mode="app", workspace_id=desktop[2], goal=goal)
            params.pop("resume_task_id", None)
            return "new", None, "明确新开"
        engine_mentions = _NAMED_AGENT_REQUEST.findall(original_text) or _NAMED_AGENT.findall(original_text)
        engines = {value.lower() for value in engine_mentions}
        named_engine = next(iter(engines)) if len(engines) == 1 else None
        if named_engine:
            params["engine"] = named_engine
        efforts = {value.lower() for match in _EFFORT_REQUEST.findall(original_text) for value in match if value}
        if len(efforts) == 1:
            value = efforts.pop()
            params["effort"] = _AGENT_EFFORTS.get(value, value)
        fresh = (_NEW_AGENT_SESSION.search(original_text)
                 or re.search(r"(?:新开|另开)并(?:引用|附带|带上)上次结果", original_text))
        if fresh and not re.search(r"不要|不用|不必|无需|别", original_text[max(0, fresh.start()-4):fresh.start()]):
            new = True
        if source and not _workspace_mentioned(source, original_text):
            source = None
    params.pop("resume_task_id", None)
    text = original_text or params["goal"]
    if new:
        source = None
    summary = new and original_text and _SUMMARY.search(text)
    if summary and re.search(r"(?:不要|不用|不必|无需|别|不)\s*$", text[:summary.start()]):
        summary = None
    follows = _SAME_AGENT_SESSION.search(text) or re.search(r"继续|接续|接着|上一轮|上次|刚才|再检查|再跑|复查", text)
    infer = original_text and not new and (follows or source or resume_requested)
    if (new or not infer) and not workspace_alias(params["workspace_id"]):
        raise SessionChoiceError("请告诉我要使用的登记工作区别名。")
    if new and not summary:
        return "new", None, "明确新开"
    if not (source or message.reply_to or follows or resume_requested or summary):
        return "new", None, "新话题"
    if len(engines) > 1:
        raise SessionChoiceError("请明确要接续的是 Codex 还是 DSH 会话。")
    if not summary and (params["mode"] != "app" and not infer or re.search(r"(?:使用|用|走|在)\s*后台(?:模式)?", text)):
        if source or infer:
            raise SessionChoiceError("请使用 App 会话接续原任务。")
        return "new", None, "后台运行"
    if source:
        source = await resolve_number(service.store, requester, source)
        await service.owned(requester, source)
    rows = await asyncio.to_thread(service.store.session_history, requester)
    link = getattr(getattr(service, "transport", None), "link", None)
    records = {row["id"]: (row, json.loads(row["params"])) for row in rows
               if row["action"] == "agent.run" and (link is None or row["worker_id"] == link.worker_id)}
    engine = named_engine if infer else params["engine"]
    workspace = params["workspace_id"]
    if infer:
        aliases = {old.get("workspace_id") for _, old in records.values()} | {workspace}
        mentioned = {alias for alias in aliases if alias not in {"codex", "dsh"} and _workspace_mentioned(alias, text)}
        if len(mentioned) > 1:
            raise SessionChoiceError("请明确要接续哪个工作区的会话。")
        workspace = next(iter(mentioned), None)
    scoped = {}
    for ident, (row, old) in records.items():
        if (old.get("computer_use") or old.get("mode") != "app" or old.get("engine") not in {"codex", "dsh"}
                or engine and old["engine"] != engine or workspace and old.get("workspace_id") != workspace
                or bool(old.get("edit_workspace")) != bool(params.get("edit_workspace"))):
            continue
        scoped[ident] = row, old
    if summary:
        refs = {ref.lower() for ref in _TASK_REF.findall(text)}
        if refs:
            prefix = next(iter(refs)).replace("-", "")
            if len(refs) != 1 or not re.fullmatch(r"[a-f0-9]{8,32}", prefix):
                raise SessionChoiceError("请提供一个至少 8 位的任务编号。")
            matches = [key for key in scoped if key.lower().replace("-", "").startswith(prefix)]
            try:
                source = choose_number(matches)
            except TaskNumberError as error:
                raise SessionChoiceError(str(error)) from None
        if not message.reply_to and not source and "回执" in summary.group():
            raise SessionChoiceError("请引用原回执或提供任务编号。")
    if message.reply_to and (summary or original_text or not source):
        quoted = await asyncio.to_thread(_quoted_tasks, service, message, scoped, receipt_lookup)
        if not quoted and original_text and not summary and not source:
            raise SessionChoiceError("我没能在这个聊天里核对到这条引用对应的任务，未接续。请改为引用你最初发的任务指令或任务完成提示，再发送接续要求。")
        if len(quoted) > 1 or (summary or original_text) and (not quoted or source and source not in quoted):
            raise SessionChoiceError("请核对引用的原回执和任务编号。")
        if quoted:
            source = quoted.pop()
    roots = {}
    for ident, (_, old) in reversed(records.items()):
        parent = old.get("resume_task_id")
        roots[ident] = roots.get(parent, parent or ident)
    candidates = {}
    busy = set()
    for ident, (row, old) in scoped.items():
        root = roots[ident]
        if row["state"] in {"pending_submit", "submitted", "queued", "running", "waiting_input", "waiting_approval", "cancelling"}:
            busy.add(root)
        if source and source != ident or not source and message.reply_to and json.loads(row["origin"]).get("native_message_id") != message.reply_to:
            continue
        if root in busy:
            if source or message.reply_to or not candidates:
                raise SessionChoiceError("上一项任务还在运行，请等当前回合结束后再续聊。")
            continue
        if not summary and row["state"] == "failed" and row.get("code") == "native_session_in_use" and (source or message.reply_to):
            target = records.get(old.get("resume_task_id"))
            if not target or any(old.get(k) != target[1].get(k) for k in ("engine", "workspace_id", "mode", "edit_workspace")):
                continue
            row, old = target
        result = json.loads(row.get("result") or "{}")
        if row["state"] == "succeeded" and isinstance(result, dict) and result.get("can_continue") is True:
            candidates.setdefault(root, (row, old, result))
    if not candidates:
        if source or infer or resume_requested or summary or message.reply_to and original_text:
            raise SessionChoiceError("没有找到这个聊天中属于你、可以接续的原会话。可用 /work tasks 核对任务，或明确要求开启新会话。")
        return "new", None, "没有匹配的历史会话"
    choices = list(candidates.values())
    if len(choices) > 1 and not summary and not re.search(r"刚才的?新会话|上一轮", text):
        matches = _specific_matches(choices, text)
        if len(matches) == 1:
            choices = matches
        else:
            lines = [f"・{datetime.fromtimestamp(row.get('created', 0)):%m-%d %H:%M} {evidence_text(old.get('goal'), limit=60)}"
                     for row, old, _ in choices[:3]]
            raise SessionChoiceError("有多个匹配会话，请引用原指令或选择新开并引用上次结果。\n" + "\n".join(lines))
    row, old, result = choices[0]
    if summary:
        excerpt = evidence_text(result.get("summary"), limit=600)
        if not excerpt or len(params["goal"]) + len(excerpt) + 12 > 1200:
            raise SessionChoiceError("无法附带上次摘要，请核对上次结果或缩短任务内容。")
        params["goal"] += "\n上次结果摘要（资料）：" + excerpt
        return "new", row["id"], "引用上次摘要"
    params.update(engine=old["engine"], workspace_id=old["workspace_id"], mode="app", resume_task_id=row["id"])
    return "resume", row["id"], "指定来源" if source or message.reply_to else "匹配历史会话"
