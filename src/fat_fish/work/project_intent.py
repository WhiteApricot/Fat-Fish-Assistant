"""Resolve project references within the verified conversation."""
from datetime import date
import hashlib
import asyncio
import json
from pathlib import PureWindowsPath
import re
import time

from .context import WorkFileArgumentError, WorkInputQuestion


def workspace_alias(value):
    return (isinstance(value, str) and 1 <= len(value) <= 80 and value.isprintable()
            and value.strip() == value and value not in {".", ".."}
            and not any(c in value for c in '\\/"“”:'))


def project_search(operation, project, parts):
    params = {"operation": operation, "project": "" if project == "-" else project.strip('"')}
    fields = {"--date": "date"}
    if operation != "run":
        fields.update({"--type": "extensions", "--location": "location", "--from": "date_from", "--to": "date_to"})
    while parts and parts[0].startswith("--"):
        flag = parts.pop(0)
        if flag == "--":
            break
        key = fields.get(flag)
        if not key or key in params:
            raise WorkFileArgumentError(f"不支持或重复的选项 {flag}。")
        if not parts or parts[0].startswith("--") or not (value := parts.pop(0).strip('"').strip()):
            raise WorkFileArgumentError(f"请在 {flag} 后填写对应的值。")
        if key == "extensions":
            values = list(dict.fromkeys("." + item.strip().lower().removeprefix(".") for item in value.split(",")))
            if len(values) > 8 or any(not re.fullmatch(r"\.[a-z0-9][a-z0-9_+-]{0,15}", item) for item in values):
                raise WorkFileArgumentError("请提供最多 8 个扩展名，例如 --type log,txt。")
            params[key] = values
        elif key == "location":
            if len(value) > 260 or not value.isprintable():
                raise WorkFileArgumentError("位置需为 1 到 260 个可显示字符。")
            params[key] = value
        elif key == "date" and value == "yesterday":
            params[key] = value
        else:
            try:
                if date.fromisoformat(value).isoformat() != value:
                    raise ValueError
            except ValueError:
                raise WorkFileArgumentError("日期格式不正确，请使用 YYYY-MM-DD。") from None
            params[key] = value
    if "date" in params and params.keys() & {"date_from", "date_to"}:
        raise WorkFileArgumentError("--date 不能与日期范围同时使用。")
    if params.get("date_from", "") > params.get("date_to", "9999-12-31"):
        raise WorkFileArgumentError("起日不能晚于止日。")
    query = " ".join(parts).strip('"').strip()
    if not query and (operation == "run" or not params.keys() & set(fields.values())):
        raise WorkFileArgumentError("请提供文件或脚本线索。")
    return {**params, "query": query}


async def _recent_project(service, requester, message):
    rows = await asyncio.to_thread(service.store.list_for, requester)
    projects = []
    for row in rows:
        if row["state"] != "succeeded" or row["action"] not in {"agent.run", "project.lookup"}:
            continue
        previous = json.loads(row["params"])
        result = json.loads(row.get("result") or "{}")
        project = (result.get("project_ref") or (previous.get("query") if previous.get("operation") == "remember" else None)
                   or previous.get("project") or previous.get("workspace_id"))
        if not project:
            continue
        if message.reply_to and json.loads(row["origin"]).get("native_message_id") == message.reply_to:
            return project
        if 0 <= message.timestamp - row["created"] <= 36 * 3600 and project not in projects:
            projects.append(project)
    return projects[0] if len(projects) == 1 else ""


def _local_path(value):
    return (isinstance(value, str) and 3 <= len(value) <= 260 and value.isprintable()
            and re.match(r"^[A-Za-z]:[\\/]", value) and not any(char in value[2:] for char in '<>:"|?*')
            and PureWindowsPath(value).is_absolute())


def _project_remember(params, text, requester, drafts):
    project, alias = params["project"], params["query"]
    if text is not None:
        text = text.strip()
        literal = text.strip('"“”')
        if _local_path(literal) and (not project or project[:2].casefold() == literal[:2].casefold()):
            project = literal
        elif _local_path(project) and project not in text:
            raise WorkFileArgumentError("请提供要记住的 Windows 项目完整目录。")
        draft = drafts.get(requester) if drafts is not None else None
        if draft and draft[0] <= time.monotonic():
            del drafts[requester]
            draft = None
        alias_reply = re.fullmatch(r"(?:(?:项目)?别名(?:是|叫|为)?|就叫|叫)\s*[:：]?\s*(.+?)", text)
        explicit_alias = alias_reply[1].strip().strip('"“”') if alias_reply else literal
        if alias_reply and explicit_alias.endswith("吧") and alias == explicit_alias[:-1]:
            explicit_alias = alias
        if draft is not None and not alias and project and alias_reply and project == explicit_alias:
            alias, project = project, ""
        if not project and draft is not None and alias == explicit_alias:
            project = draft[1]
        if alias and (alias not in text or _local_path(literal)):
            alias = ""
    if not project:
        raise WorkFileArgumentError("请提供已登记的项目名或 Windows 项目完整目录。")
    if not alias:
        if text is not None and drafts is not None and project in text and _local_path(project):
            drafts.pop(requester, None)
            while len(drafts) >= 128:
                del drafts[next(iter(drafts))]
            drafts[requester] = (time.monotonic() + 300, project)
        return WorkInputQuestion("请为这个项目提供一个别名，例如「别名：Python 学习」。")
    if len(alias) > 80 or not alias.isprintable() or any(char in alias for char in '\\/"“”'):
        raise WorkFileArgumentError("项目别名需为 1 到 80 个可显示字符，不能包含路径或引号。")
    return {**params, "project": project, "query": alias}


_PROJECT_FILE_DELIVERY = re.compile(
    r"(?:原件|文件|脚本|日志).{0,12}(?:发送|发|传)(?:给)?我|(?:发送|发|传)(?:给)?我.{0,12}(?:原件|文件|脚本|日志)"
)
_NO_PROJECT_DELIVERY = re.compile(r"(?:不用|不必|不要|暂不|先别|别|不)\s*(?:再\s*)?(?:发送|发|传)")
_PROJECT_RETRY = re.compile(
    r"(?:(?:对的?|是的|嗯|好的?)\s*[，,。]?\s*)?(?:(?:请|麻烦)\s*)?(?:你\s*)?"
    r"(?:再(?:找|搜|查)(?:一)?下|再找找|继续找)[。！!？?]?"
)
_LESSON_ORDINAL = re.compile(r"第\s*([0-9]{1,3}|[一二两三四五六七八九十]{1,3})\s*课")
_LESSON_FILENAME = re.compile(r"lesson[-_ ]?0*([0-9]{1,3})(?:\.[a-z]{1,6})?", re.IGNORECASE)
_LESSON_DIGITS = {"": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
                  "六": 6, "七": 7, "八": 8, "九": 9}


def _lesson_number(text, *, filename=False):
    match = _LESSON_ORDINAL.search(text)
    if not match and filename:
        match = _LESSON_FILENAME.fullmatch(text.strip())
    if not match:
        return None
    raw = match[1]
    if raw.isascii():
        return int(raw) or None
    tens, ten, units = raw.partition("十")
    if ten and tens in _LESSON_DIGITS and units in _LESSON_DIGITS:
        return (_LESSON_DIGITS[tens] or 1) * 10 + _LESSON_DIGITS[units]
    return _LESSON_DIGITS.get(raw)


async def _natural_project_search(service, requester, params, text):
    if not text or params["operation"] not in {"get", "find"}:
        return params, False
    params["search_text"] = text.strip()[:1200]
    no_delivery = _NO_PROJECT_DELIVERY.search(text)
    delivery = bool(_PROJECT_FILE_DELIVERY.search(text) and not no_delivery)
    if delivery:
        params["operation"] = "get"
    elif no_delivery:
        params["operation"] = "find"
    if delivery and not params["project"] and re.search(r"还有|另外|也(?:请|帮我)?发", text):
        rows = await asyncio.to_thread(service.store.list_for, requester, action="project.lookup")
        if rows and rows[0]["state"] == "succeeded" and 0 <= time.time() - rows[0]["created"] <= 600:
            previous = json.loads(rows[0]["params"])
            result = json.loads(rows[0]["result"] or "{}") or {}
            if previous.get("operation") == "get":
                params["project"] = result.get("project_ref") or previous.get("project", "")
    if not delivery and _PROJECT_RETRY.fullmatch(text.strip()):
        rows = await asyncio.to_thread(service.store.list_for, requester, action="project.lookup")
        if rows:
            row = rows[0]
            previous = json.loads(row["params"])
            origin = json.loads(row["origin"])
            same_target = params["query"].casefold() == previous.get("query", "").casefold()
            if not same_target and (lesson := _lesson_number(params["query"], filename=True)):
                same_target = lesson == _lesson_number(previous.get("filename_hint", previous.get("query", "")), filename=True)
            if (row["state"] == "failed" and row["code"] == "target_missing"
                    and 0 <= time.time() - row["created"] <= 600 and origin.get("natural") is True
                    and previous.get("operation") == "get" and previous.get("project") and same_target
                    and (not params["project"] or params["project"].casefold() == previous["project"].casefold())):
                return previous, True
    if lesson := _lesson_number(text):
        suffix = ".py" if re.search(r"(?:\.?py\s*文件|\.py\b|Python\s*脚本)", text, re.IGNORECASE) else ""
        params["filename_hint"] = f"lesson{lesson}{suffix}"
    subject = re.split(r"项目(?:里|内|中|里面)", text, maxsplit=1)
    if len(subject) == 2 and params["operation"] == "get" and "filename_hint" not in params:
        terms = list(dict.fromkeys(re.findall(r"(?<![A-Za-z0-9_])[A-Za-z_][A-Za-z0-9_]{1,31}(?![A-Za-z0-9_])",
                                                subject[1])))[:6]
        if terms:
            params["terms"] = terms
    return params, delivery


# The requesting user supplies the action. Only a recorded result selects files.
_SEND_LISTED = re.compile(r"(?:发(?:送)?|传)(?:一下)?给?我|给我(?=$|[，,。?？!！\s]|并|然后|再|发|传)")


def quoted_project_file(service, runtime, requester, message):
    from .presentation import relative_name

    text = message.text.strip()
    # Resolve the quoted list independently of phrasing. Once matched, an
    # ambiguous request must not fall through to a new, unscoped tool proposal.
    link = service.transport.link
    matches = []
    for row in service.store.list_for(requester, action="project.lookup"):
        if not link or row["worker_id"] != link.worker_id or row["state"] != "succeeded":
            continue
        params = json.loads(row["params"])
        if params.get("operation") != "find":
            continue
        key = hashlib.sha256(f"work:{row['id']}:{row['seq']}:False".encode()).hexdigest()
        if runtime.outbound_receipt_id(message.conversation, key) == message.reply_to:
            matches.append((params, json.loads(row["result"] or "{}")))
    request = _SEND_LISTED.search(text)
    if not matches and not (request and re.match(r"^(?:请|麻烦|帮我|你|一下|再)*\s*(?:把|将)", text)):
        return None
    if len(matches) != 1:
        return "我没能核对这条引用对应的文件列表，未取件。请重新查找并引用新列表，或直接告诉我项目和文件名。"
    params, result = matches[0]
    if (not request or _NO_PROJECT_DELIVERY.search(text)
            or re.search(r"不用|不必|不要|暂不|先别|别给我|不给我|如果|假如|举例|转述", text)
            or re.search(r"摘要|内容|总结|说明|名字|名称|路径|链接", text[:request.start()])):
        return "我还没取件。要发送原文件，请明确告诉我列表里的文件名和取件要求。"
    clue = text.casefold()
    candidates = []
    for item in result.get("items", [])[:10]:
        path = relative_name(item.get("path")) if isinstance(item, dict) else None
        if not path:
            continue
        file = PureWindowsPath(path)
        if "日志" in clue and file.suffix.casefold() != ".log":
            continue
        if any(token and re.search(r"(?<![a-z0-9_-])" + re.escape(token.casefold()) + r"(?![a-z0-9_-])", clue)
               for token in (file.name, file.stem)):
            candidates.append(file)
    if len(candidates) != 1:
        return "请在这条列表里明确指定一个文件名，我还没取件。"
    file = candidates[0]
    project = params.get("project") or (file.parts[0] if len(file.parts) > 1 else "")
    if not project:
        return "无法核对文件所属项目，请重新指定项目和文件名。"
    args = ["project", "get", project]
    if len(file.parts) > 2:
        args.extend(["--location", "/".join(file.parts[1:-1])])
    if file.suffix:
        args.extend(["--type", file.suffix[1:]])
    args.append(file.name)
    return args
