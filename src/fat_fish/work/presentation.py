"""Chinese operator-facing Work messages, separate from persisted wire values."""
import re

from fat_fish.memory.experience import sensitive_information


ERROR_TEXT = {
    "capture_timeout": "登记窗口在 5 秒内没有响应，请检查该窗口后重试",
    "search_incomplete": "搜索范围过大，尚未查完，请指定子目录或补充文件线索",
    "agent_execution_failed": "任务引擎未能完成执行，请查看对应应用是否正常运行",
    "approval_denied": "操作未获批准，或批准后本机授权已变化",
    "approval_expired": "确认已超时，请重新发起任务",
    "artifact_conflict": "收到的任务产物与先前记录不一致，未继续传输",
    "artifact_expired": "任务产物已超过保留期限，请重新发起任务",
    "artifact_invalid": "任务产物未通过完整性检查",
    "artifact_missing": "找不到任务产物，请核对原任务结果",
    "artifact_offset": "文件传输中断或偏移不一致，请重新取件",
    "artifact_quota": "电脑上的任务暂存空间不足",
    "artifact_too_large": "文件或截图超过此次传输的大小限制",
    "capability_unavailable": "电脑当前没有启用这项功能",
    "capture_unavailable": "电脑未能从指定窗口取得可用画面",
    "computer_use_unavailable": "电脑未配置可用的界面操作功能，或目标窗口不在登记范围内",
    "delivery_failed": "任务结果未能送达聊天平台，请查看任务详情后再领取",
    "desktop_locked": "Windows 桌面可能已锁定或当前不可交互，请解锁电脑后再试",
    "engine_credentials_missing": "任务引擎缺少有效的登录凭据",
    "engine_edit_scope_required": "该工作区尚未登记允许编辑的文件",
    "engine_effort_unavailable": "任务引擎不支持所选推理强度，请核对引擎设置",
    "engine_model_unavailable": "所选模型不可用，请核对任务引擎的模型设置",
    "engine_input_required": "任务引擎需要补充输入，请打开对应应用查看提示",
    "dsh_api_key_missing": "后台 DSH 没有可用的 DeepSeek API 密钥，请检查 Worker 凭据配置，无需重新登录桌面应用",
    "dsh_api_key_rejected": "DeepSeek 拒绝了后台 DSH 的 API 密钥，请检查 Worker 凭据配置",
    "engine_login_required": "请先在电脑上的对应应用完成登录",
    "engine_tool_limit": "本轮使用本机工具的次数已达上限",
    "engine_workspace_unavailable": "该工作区未登记给所选引擎，或项目登记已失效。请核对工作区名称和该引擎的项目授权",
    "engine_unavailable": "电脑上的任务引擎不可用，请核对它的安装和启动状态",
    "execution_error": "电脑执行时遇到错误，请查看 Worker 日志",
    "execution_timeout": "电脑未在任务时限内完成操作",
    "expired": "任务提交或本机授权已超时",
    "filename_too_long": "文件名太长，请缩短后再试",
    "invalid_agent_request": "任务引擎、运行方式或登记工作区的参数不符合要求",
    "invalid_argument": "任务参数不符合要求，请核对指令和登记对象",
    "invalid_artifact_receipt": "未能核对文件传输回执",
    "invalid_capture_size": "目标画面大小超出截图功能支持的范围",
    "invalid_configuration": "Worker 的本机配置不完整或无法使用",
    "invalid_connection": "任务连接已失效，请重新连接电脑",
    "invalid_engine": "指定的任务引擎不受支持",
    "invalid_engine_event": "未能读懂任务引擎的返回结果",
    "invalid_handshake": "电脑与肥鱼助手未能建立有效连接",
    "invalid_model_request": "任务引擎发出的模型请求不符合要求",
    "invalid_proxy_configuration": "任务引擎的代理配置无效，请核对电脑上的代理设置",
    "invalid_task_id": "任务编号无效，请从任务列表核对编号",
    "message_too_large": "请求内容超过电脑接收的大小限制",
    "model_relay_denied": "当前配置未允许任务引擎使用此模型连接",
    "name_conflict": "保存目录已有太多同名副本，请改名后重试",
    "native_app_unavailable": "电脑上未找到可用的桌面应用或原生会话接口。请核对原生应用及其项目授权，或用 /work agent <引擎> background <项目> <要求> 新开后台任务",
    "native_session_missing": "电脑上的应用找不到要接续的原会话，请核对该会话仍能在应用中打开，再使用原任务编号接续",
    "native_session_busy": "原会话还有一轮未结束，请等这一轮结束后再接续",
    "native_session_in_use": "原 Codex 会话仍被占用，本次未开始。请等写入方释放后引用失败回执重试，或明确要求新开会话",
    "native_session_read_failed": "Codex 未能读取原会话，请检查桌面应用能否打开该会话",
    "native_session_history_failed": "Codex 未能读取原会话的最近一轮，请检查该会话的历史是否正常显示",
    "native_session_resume_failed": "Codex 找到了原会话，但无法接续，请检查桌面应用中的会话状态",
    "no_pending_request": "当前没有还在等待回答或确认的操作",
    "outcome_unknown": "未能确认电脑是否完成操作，请先核对现场后再决定是否重试",
    "overwrite_unavailable": "本机磁盘不支持本次安全覆盖，可以改为保存一份新文件",
    "permission_denied": "当前授权不足、已撤销，或目标不在本机登记范围内",
    "queue_full": "电脑上的待处理任务过多，请等现有任务完成后再试",
    "render_failed": "电脑未能显示彩蛋，请检查当前的 Windows 桌面状态",
    "request_changed": "正在等候的操作已变化，请重新核对最新提示",
    "request_expired": "这次回答或确认已超时，请重新发起任务",
    "restarted_before_settlement": "Worker 在结果确认前重启，请先核对电脑上的实际结果",
    "script_failed": "脚本执行失败，请查看返回的日志",
    "submission_conflict": "已有同一任务编号的请求，但参数不一致，请核对原任务",
    "target_ambiguous": "找到多个符合登记条件的窗口，无法确定要操作哪一个",
    "target_busy": "目标当前正忙、被占用或不可交互",
    "target_changed": "目标在任务执行前发生变化，请核对实际情况后重新发起",
    "target_missing": "找不到指定对象，请核对登记配置及电脑上的实际状态",
    "project_interpreter_unavailable": "没有为这个脚本类型登记解释器，请核对 Worker 的项目配置",
    "codex_store_unavailable": "当前 Windows 用户未找到可用的微软商店版 Codex",
    "codex_store_untrusted": "当前 Codex 商店程序未通过身份或签名检查",
    "target_unavailable": "当前无法访问这个登记对象",
    "transfer_incomplete": "文件未完整送达，请重新取件",
    "unsupported_message": "当前的电脑程序不支持这项操作",
    "unsupported_workspace_content": "工作区含有目前不支持的文件或目录结构",
    "version_unsupported": "电脑程序与肥鱼助手的版本不兼容，请核对安装版本",
    "worker_offline": "电脑当前未连接肥鱼助手",
    "worker_paused": "电脑已暂停接收新任务，请在电脑上恢复接收",
    "workspace_apply_failed": "本机校验或应用未通过",
    "workspace_edit_failed": "未能生成可应用的补丁，请检查已登记的工作区",
    "workspace_size_exceeded": "登记工作区超过这次编辑可处理的大小限制",
}
TARGET_MISSING_TEXT = {
    "agent.run": "找不到登记工作区、应用窗口或运行所需的程序",
    "effect.play": "找不到指定的显示器，请核对当前连接的显示器",
    "file.find": "找不到指定的搜索目录，请核对登记目录",
    "file.get": "找不到指定文件，请核对登记目录和文件相对路径",
    "file.list": "找不到指定目录，请核对登记目录和子目录",
    "file.put": "找不到保存目录或要替换的文件，请核对登记目录",
    "file.stat": "找不到要覆盖的同名文件，可以先保存一份新文件",
    "screen.capture": "找不到指定的显示器或窗口，请核对应用名或窗口标题",
    "script.run": "找不到登记脚本或运行它所需的程序",
    "workspace.apply": "找不到登记工作区或应用补丁所需的程序",
}
SHARED_CAPTURE_TEXT = {
    "capability_unavailable": "电脑当前未开放共享截图",
    "capture_unavailable": "暂时取不到共享窗口的画面，请让主人检查窗口",
    "invalid_capture_size": "已设置的共享区域无法截取，请让主人核对共享截图设置",
    "invalid_configuration": "目前的共享截图设置无法使用，请联系主人",
    "permission_denied": "共享截图未获授权或授权已撤销",
    "target_ambiguous": "当前无法确定要共享的窗口，请让主人检查共享截图设置",
    "target_busy": "共享窗口暂时不可用，请让主人检查窗口是否仍然打开",
    "target_changed": "共享窗口已变化，请让主人检查窗口后再试",
    "target_missing": "找不到已登记的共享窗口，请让主人打开该窗口或核对共享截图设置",
}
EFFECT_SKIP_TEXT = {
    "desktop_busy": "桌面正忙",
    "desktop_unavailable": "桌面当前不可用",
    "fullscreen": "当前有全屏应用",
    "local_preference": "本机设置暂停了动画",
    "presentation": "当前处于演示模式",
    "quiet_time": "系统处于安静时段",
    "reduced_motion": "本机关闭了动画效果",
}
CANCELLED_OR_INTERRUPTED = {
    "interrupted": "任务被中断，电脑未返回完整结果",
    "outcome_unknown": ERROR_TEXT["outcome_unknown"],
    "expired": ERROR_TEXT["expired"],
}


def failure_text(action, state, code, *, shared=False):
    code = code if isinstance(code, str) else ""
    fallback = CANCELLED_OR_INTERRUPTED.get(state, "电脑没有提供明确原因，请核对本机状态后再试")
    if shared and action == "screen.capture":
        return SHARED_CAPTURE_TEXT.get(code, ERROR_TEXT.get(code, fallback))
    if action == "screen.capture" and code == "target_ambiguous":
        return "匹配到多个窗口，无法确认目标，请提供更具体的窗口标题"
    if code == "target_missing":
        return TARGET_MISSING_TEXT.get(action, ERROR_TEXT[code])
    if code == "target_changed" and action == "workspace.apply":
        return "原工作区的提交或文件已变化"
    return ERROR_TEXT.get(code, fallback)


def effect_skip_text(code):
    return EFFECT_SKIP_TEXT.get(code if isinstance(code, str) else "", "电脑未说明具体原因")


_ABSOLUTE_PATH = re.compile(r"(?:[A-Za-z]:[/\\]|\\\\|(?<!\w)/(?:home|Users|var|etc|private|tmp)/)")
_SHA256_LABEL = r"(?<![A-Za-z0-9])sha[\s_‐‑–—-]?256(?![A-Za-z0-9])"
_SHA256_NOTE = re.compile(rf"[（(][^()（）\r\n]*{_SHA256_LABEL}[^()（）\r\n]*[）)]", re.IGNORECASE)
_SHA256_MENTION = re.compile(_SHA256_LABEL, re.IGNORECASE)
_LABELLED_DIGEST = re.compile(rf"{_SHA256_LABEL}\s*(?:[:：=]|为|is)?\s*[\x60'\"]?[0-9a-f]{{6,64}}(?![A-Za-z0-9])",
                              re.IGNORECASE)
_HASH_VALUE = re.compile(r"(?<![0-9a-f])[0-9a-f]{4,63}(?:…|\.{3})[0-9a-f]{3,63}(?![0-9a-f])"
                         r"|(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])", re.IGNORECASE)
_VERIFICATION = re.compile(r"写入[前时后]|写后|读取[前时后]|重新读取|再次读取|并发校验|已(?:通过|验证|核对)"
                           r"|(?:校验|验证|核对)(?:了|通过)|(?:verif|validat|compar)ed|optimistic|read back",
                           re.IGNORECASE)
_SENTENCE_BREAK = re.compile(r"(?<=[。！？；])|(?<=[.!?;])(?=\s)")


def evidence_text(text, *, limit):
    if not isinstance(text, str):
        return ""
    return "\n".join("[含本机绝对路径，已省略]" if _ABSOLUTE_PATH.search(line) else line
                     for line in text.splitlines()).strip()[:limit]


_AGENT_METADATA = re.compile(
    r"^\s*(?:[-*・]\s*)?(?:\*\*)?(?:模型(?:和思考强度)?|思考强度|推理强度|model|effort|reasoning effort)(?:\*\*)?\s*[:：]",
    re.IGNORECASE,
)


def agent_receipt_text(text, result):
    if not isinstance(text, str):
        return ""
    model = result.get("model") if isinstance(result, dict) else None
    return "\n".join(line for line in text.splitlines() if not _AGENT_METADATA.match(line)
                     and not (isinstance(model, str) and model and model.casefold() in line.casefold())).strip()


def relative_name(value):
    if (not isinstance(value, str) or not value or value.startswith(("/", "\\"))
            or re.match(r"^[A-Za-z]:", value) or ".." in re.split(r"[/\\]", value)
            or not value.isprintable()):
        return ""
    return value[:240]


def edit_summary_text(result, *, limit):
    """Keep useful edit prose and omit internal digest verification from the receipt."""
    summary = result.get("summary") or result.get("text")
    lines = []
    if isinstance(summary, str):
        for line in summary.splitlines():
            if line.startswith("diff --git "):
                break
            line = _SHA256_NOTE.sub(
                lambda note: "" if _LABELLED_DIGEST.search(note[0]) or _HASH_VALUE.search(note[0])
                or _VERIFICATION.search(note[0]) else note[0], line
            )
            parts = _SENTENCE_BREAK.split(line)
            line = "".join(part for part in parts if not _HASH_VALUE.search(part)
                           and not _LABELLED_DIGEST.search(part)
                           and not (_SHA256_MENTION.search(part) and _VERIFICATION.search(part))).strip()
            if line and line.strip("-*•0123456789. "):
                lines.append(line)
    if text := evidence_text("\n".join(lines), limit=limit):
        return text
    receipts = result.get("tool_receipts")
    if not isinstance(receipts, list):
        return ""
    paths = dict.fromkeys(
        path for receipt in receipts[:64]
        if isinstance(receipt, dict) and receipt.get("tool") == "write_file"
        and receipt.get("verified") is True and (path := relative_name(receipt.get("target")))
    )
    return ("编辑过程中已写入 " + "、".join(paths))[:limit] if paths else ""


def screen_target_text(value):
    if not isinstance(value, str):
        return ""
    names = {"primary": "主显示器（primary）", "desktop": "整个桌面（desktop）", "shared": "共享窗口（shared）"}
    if value in names:
        return names[value]
    if re.fullmatch(r"display:[1-9][0-9]{0,3}", value):
        return f"显示器 {value.split(':', 1)[1]}（{value}）"
    return f"已登记窗口「{value}」" if re.fullmatch(r"[\w.-]{1,64}", value) else ""


def approval_action_text(action):
    """Render the bounded desktop operation without raw keys, paths or credentials."""
    if not isinstance(action, dict) or action.get("tool") != "computer_action":
        return ""
    operation, arguments = action.get("action"), action.get("arguments")
    if not isinstance(arguments, dict):
        return ""
    ident = arguments.get("id")
    control = (f"控件「{ident}」" if isinstance(ident, str) and re.fullmatch(r"[\w .-]{1,120}", ident)
               and not sensitive_information(ident) else "目标控件")
    if operation == "click":
        return f"拟执行：点击{control}。"
    if operation == "scroll":
        direction = arguments.get("direction")
        direction = {"up": "向上", "down": "向下"}.get(direction) if isinstance(direction, str) else None
        return f"拟执行：在{control}{direction}滚动。" if direction else ""
    if operation == "type":
        text = arguments.get("text")
        if not isinstance(text, str):
            return ""
        if sensitive_information(text) or _ABSOLUTE_PATH.search(text):
            return f"拟执行：在{control}输入 {len(text)} 个字符，内容包含敏感信息或本机路径，已隐藏。"
        return f"拟执行：在{control}输入「{text[:160]}」" + ("（显示前 160 字）" if len(text) > 160 else "") + "。"
    return ""
