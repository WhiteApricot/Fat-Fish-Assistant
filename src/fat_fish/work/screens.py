"""Target validation and scoped OCR evidence for Work screenshots."""
from fat_fish.memory.experience import sensitive_information


def window_target(target):
    return (isinstance(target, str) and target not in {"primary", "desktop", "shared"}
            and not target.startswith("display:") and bool(target.strip()))


def capture_params(words, *, natural=False):
    if not words:
        if natural:
            raise ValueError("Missing screenshot target")
        return {}
    describe = words[-1] == "describe"
    names = words[:-1] if describe else words
    if not names:
        if natural:
            raise ValueError("Missing screenshot target")
        names = ["primary"]
    target = " ".join(names).strip()
    if target.startswith('"') and target.endswith('"'):
        target = target[1:-1].strip()
    elif target.startswith('window:"') and target.endswith('"'):
        target = "window:" + target[8:-1].strip()
    query = target.removeprefix("window:").strip()
    if (not query or len(query) > 200 or not query.isprintable() or '"' in query
            or describe and target != "primary" and not window_target(target)):
        raise ValueError("Invalid screenshot target")
    return {"target": target, **({"describe": True} if describe else {})}


def observation(result, *, window):
    # Worker only sets this marker after capturing and rechecking the selected window.
    if window and result.get("window_target") is not True:
        return {"state": "succeeded", "window_title": "", "visible_text": []}
    title = result.get("foreground_title")
    lines = result.get("visible_text")
    safe_title = title[:200] if isinstance(title, str) and not sensitive_information(title) else ""
    text = [line[:120] for line in lines[:8] if isinstance(line, str) and not sensitive_information(line)] \
        if isinstance(lines, list) else []
    key = "window_title" if window else "foreground_title"
    return {"state": "succeeded", key: safe_title, "visible_text": text}


def window_description(evidence):
    title = evidence.get("window_title")
    lines = evidence.get("visible_text")
    label = f"指定窗口「{title}」" if title else "指定窗口"
    if lines:
        return label + "中识别到的文字：" + "、".join(lines)
    return label + "已截图，未能核实窗口中的文字。"
