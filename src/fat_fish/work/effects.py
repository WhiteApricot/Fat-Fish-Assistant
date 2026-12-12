"""Prepare bounded render-only effects for the Windows Worker."""
import asyncio
import json
import re
import shlex
import unicodedata


ANIMATIONS = {"hearts": "爱心动画", "fireworks": "烟花动画"}
EFFECT_SWITCHES = {"animation": "动画", "popup": "弹窗",
           "danmaku": "滚动弹幕", "floating": "浮现文字"}
EFFECTS = {**ANIMATIONS, **{key: label for key, label in EFFECT_SWITCHES.items() if key != "animation"}}
DANMAKU_MAX_TEXTS = 40
DANMAKU_ARGUMENT_LIMIT = 2 * DANMAKU_MAX_TEXTS + 17
DANMAKU_JSON_LIMIT = 50_000
_TEXT_COUNT = r"([0-9]+|[零一二两三四五六七八九十百千万]+)\s*(?:条|句)"
_DANMAKU_COUNT = re.compile(
    r"(?:再来|生成|准备|播放|展示|追加|写|发|放|来)\s*(?:一共|总计|共)?\s*" + _TEXT_COUNT
)
_DANMAKU_COUNT_WITH_TYPE = re.compile(_TEXT_COUNT + r"(?:不同的|短|新的|滚动的)?弹幕")
_DANMAKU_THEME = re.compile(r"以([^，。？！!？\r\n]{1,120}?)为主题")
_CN_DIGITS = dict(zip("一二三四五六七八九", range(1, 10), strict=True), 两=2)
TARGET = re.compile(r"primary|all|display:[1-9][0-9]{0,3}")
NATURAL_PRIMARY = {"主屏", "主屏幕", "主显示器", "电脑屏幕", "群主电脑", "群主电脑屏幕", "群主电脑主屏"}
COLOR = re.compile(r"#[0-9a-fA-F]{6}")
POSITIONS = {f"{vertical}-{horizontal}"
             for vertical in ("top", "middle", "bottom") for horizontal in ("left", "center", "right")}
POSITIONS.add("center")
COMMON = {"effect", "seconds", "target"}
STYLE = {"font", "size", "color", "border"}
FIELDS = {
    **{name: set() for name in ANIMATIONS}, "popup": {"texts", "title", "buttons", "position", "width", "height"},
    "danmaku": {"texts", "speed"} | STYLE, "floating": {"texts", "position"} | STYLE,
}
NUMBERS = {"seconds": (1, 8), "size": (16, 96), "speed": (60, 720), "count": (1, 5),
           "width": (220, 960), "height": (140, 720)}


class EffectPreparationError(ValueError):
    pass


class EffectDisabledError(EffectPreparationError):
    pass


def argument_problem(error):
    return {
        "Missing effect": "请指定要播放的彩蛋类型，例如 hearts、fireworks、popup、danmaku 或 floating。",
        "Unsupported effect": "没有这个彩蛋类型。可选 hearts、fireworks、popup、danmaku 或 floating。",
        "Unsupported effect options": "该彩蛋不支持其中一个选项，请核对选项名与彩蛋类型。",
        "Invalid effect display": "显示目标格式不正确。请填写 primary、all 或 display:序号。",
        "Invalid effect color": "颜色需为六位十六进制 RGB 颜色，例如 #2288FF。",
        "Invalid effect text": "标题、字体或主题超出长度限制或包含不可显示字符。",
        "Invalid effect position": "位置格式不正确，例如 center 或 bottom-right。",
        "Invalid effect body": "请提供符合该彩蛋数量与长度限制的非空文案。",
        "Invalid popup buttons": "弹窗按钮需要 1 到 4 个不重复的短标签，并选择一个显示器。",
        "Choose direct text or a theme": "请在提供文案和按主题生成之间选择一种。",
        "Effect options need values": "有彩蛋选项缺少对应的值。",
        "Repeated effect option": "该彩蛋选项重复填写了。",
        "No closing quotation": "引号未闭合，请用成对的英文引号包住完整文案。",
    }.get(str(error), "彩蛋选项的格式不正确，请核对选项名、数值和引号。")


def plain(value, limit, *, multiline=False):
    return (isinstance(value, str) and 0 < len(value.strip()) <= limit and len(value) <= limit
            and not any(unicodedata.category(char) in {"Cc", "Cs", "Cf", "Zl", "Zp"}
                        and not (multiline and char == "\n") for char in value))


def validate(params, *, preparing=False):
    effect = params.get("effect")
    if not isinstance(effect, str) or effect not in EFFECTS:
        raise ValueError("Unsupported effect")
    allowed = COMMON | FIELDS[effect]
    themed = preparing and effect in {"danmaku", "floating"} and "theme" in params
    if themed:
        allowed |= {"theme", "count"}
    if set(params) - allowed:
        raise ValueError("Unsupported effect options")
    interactive = "buttons" in params
    if interactive:
        buttons = params["buttons"]
        if (not isinstance(buttons, list) or not 1 <= len(buttons) <= 4 or not all(plain(label, 60) for label in buttons)
                or len({label.strip() for label in buttons}) != len(buttons) or params.get("target") == "all"):
            raise ValueError("Invalid popup buttons")
    for key, (low, high) in NUMBERS.items():
        if key == "seconds" and interactive:
            low, high = 5, 120
        if effect == "danmaku":
            if key == "seconds":
                high = 60
            elif key == "count":
                high = DANMAKU_MAX_TEXTS
        if key in params and (type(params[key]) is not int or not low <= params[key] <= high):
            label = {"seconds": "播放时长（秒）", "size": "文字大小", "speed": "弹幕速度",
                     "count": "文案条数", "width": "弹窗宽度（像素）", "height": "弹窗高度（像素）"}[key]
            raise EffectPreparationError(f"{label}需要填写 {low} 到 {high} 之间的整数。")
    if "target" in params and (not isinstance(params["target"], str) or not TARGET.fullmatch(params["target"])):
        raise ValueError("Invalid effect display")
    for key in ("color", "border"):
        if key in params and (not isinstance(params[key], str) or not COLOR.fullmatch(params[key])):
            raise ValueError("Invalid effect color")
    for key, limit in (("font", 64), ("title", 80), ("theme", 120)):
        if key in params and not plain(params[key], limit):
            raise ValueError("Invalid effect text")
    if "position" in params and (not isinstance(params["position"], str) or params["position"] not in POSITIONS):
        raise ValueError("Invalid effect position")
    if "texts" in allowed:
        if themed:
            if "texts" in params:
                raise ValueError("Choose direct text or a theme")
        else:
            texts = params.get("texts")
            count, limit = (1, 240) if effect == "popup" else (5, 100)
            if effect == "danmaku":
                count = DANMAKU_MAX_TEXTS
            if not isinstance(texts, list) or not 1 <= len(texts) <= count:
                raise ValueError("Invalid effect body")
            multiline = effect == "floating"
            if multiline:
                texts = [t.replace("\r\n", "\n") if isinstance(t, str) else t for t in texts]
            if not all(plain(t, limit, multiline=multiline) for t in texts):
                raise ValueError("Invalid effect body")
            return dict(params, texts=texts)
    return dict(params)


def parse(args, command_text=None, *, natural=False):
    if command_text and not natural:
        head = command_text.strip().split(None, 2)
        if len(head) == 3 and head[0].lower() == "/work" and head[1] == "effect":
            args = shlex.split(head[2])
    if not args:
        raise ValueError("Missing effect")
    effect, *tokens = args
    params = {"effect": effect}
    if natural and len(tokens) == 2:
        first, second = tokens
        if first.startswith("{") and not second.startswith("--"):
            tokens = [first]
            params["target"] = second
        elif second.startswith("{") and not first.startswith("--"):
            tokens = [second]
            params["target"] = first
    if len(tokens) == 1 and tokens[0].startswith("{"):
        options = json.loads(tokens[0])
        if not isinstance(options, dict) or params.keys() & options.keys():
            raise ValueError("Invalid effect options")
        return _validate_parsed({**params, **options}, natural)
    if tokens and not tokens[0].startswith("--"):
        params["target"] = tokens.pop(0)
    if len(tokens) % 2:
        raise ValueError("Effect options need values")
    for flag, value in zip(tokens[::2], tokens[1::2], strict=True):
        if not flag.startswith("--"):
            raise ValueError("Invalid effect option")
        key = flag[2:]
        if key in {"text", "button"}:
            params.setdefault({"text": "texts", "button": "buttons"}[key], []).append(value)
            continue
        if key in params or key in {"effect", "texts", "buttons"}:
            raise ValueError("Repeated effect option")
        params[key] = int(value) if key in NUMBERS and re.fullmatch(r"[0-9]{1,3}", value) else value
    return _validate_parsed(params, natural)


def _validate_parsed(params, natural):
    target = params.get("target")
    if natural and isinstance(target, str) and target.strip() in NATURAL_PRIMARY:
        params["target"] = "primary"
    return validate(params, preparing=True)


def _count_number(value):
    if value.isdecimal():
        significant = value.lstrip("0")
        return DANMAKU_MAX_TEXTS + 1 if len(significant) > 2 else int(significant or "0")
    if any(unit in value for unit in "百千万"):
        return DANMAKU_MAX_TEXTS + 1
    if value == "零":
        return 0
    left, ten, right = value.partition("十")
    if not ten:
        return _CN_DIGITS.get(value)
    if (left and left not in _CN_DIGITS) or (right and right not in _CN_DIGITS):
        return None
    return 10 * _CN_DIGITS.get(left, 1) + _CN_DIGITS.get(right, 0)


def bind_danmaku_count(params, original_text):
    """Honor an unambiguous quantity from the current user's creative request."""
    if params["effect"] != "danmaku" or not original_text:
        return params
    quantities = _DANMAKU_COUNT.findall(original_text) or _DANMAKU_COUNT_WITH_TYPE.findall(original_text)
    matches = {_count_number(match) for match in quantities}
    matches.discard(None)
    if len(matches) != 1:
        return params
    count = matches.pop()
    if not 1 <= count <= DANMAKU_MAX_TEXTS:
        raise EffectPreparationError(f"滚动弹幕一次可播放 1 到 {DANMAKU_MAX_TEXTS} 条。")
    if "theme" in params:
        return dict(params, count=count)
    if len(params["texts"]) == count:
        return params
    themes = _DANMAKU_THEME.findall(original_text)
    if len(themes) == 1 and plain(themes[0], 120) and re.search(r"写|生成|编", original_text):
        return {**{key: value for key, value in params.items() if key != "texts"},
                "theme": themes[0].strip(), "count": count}
    raise EffectPreparationError(f"你要求 {count} 条弹幕，这次只准备了 {len(params['texts'])} 条，请重试。")


def interactive_popup(params):
    return params.get("effect") == "popup" and bool(params.get("buttons"))


def popup_selection(params, result):
    if not interactive_popup(params) or not isinstance(result, dict) or result.get("disposition") != "selected":
        return None
    index = result.get("button_index")
    buttons = params["buttons"]
    if type(index) is int and 1 <= index <= len(buttons):
        return buttons[index - 1].strip()


async def prepare(params, message, event, runtime, generate):
    rendered = dict(params)
    if "theme" in rendered:
        theme = rendered.pop("theme")
        count = rendered.pop("count", 3)
        if generate is None:
            raise EffectPreparationError("当前没有可用的主题写作模型，请用 --text 提供内容。")
        try:
            async with asyncio.timeout(12 if count <= 5 else 25):
                body = await generate(theme, count)
            texts = json.loads(body)
            if not isinstance(texts, list) or len(texts) != count:
                raise ValueError("Wrong number of effect messages")
            rendered["texts"] = texts
            validate(rendered)
        except (TimeoutError, OSError, TypeError, ValueError, AttributeError, RuntimeError) as error:
            raise EffectPreparationError("这次未能写出彩蛋文字，请重试或用 --text 提供内容。") from error
    if rendered["effect"] == "popup" and "title" not in rendered:
        getter = getattr(event, "get_sender_name", None)
        label = getter() if callable(getter) else None
        actor, room = message.sender, message.conversation

        def usable(value):
            return plain(value, 64) and value.strip() not in {actor.subject, "未知用户", "Unknown"}

        if not usable(label):
            slot = runtime.connections.get(room.provider)
            lookup = getattr(slot.provider, "policy_labels", None) if slot and slot.enabled else None
            if lookup is not None:
                try:
                    async with asyncio.timeout(2):
                        _, people = await lookup([], [actor.subject])
                    label = people.get(actor.subject)
                except (TimeoutError, OSError, TypeError, ValueError, AttributeError, RuntimeError):
                    label = None
        rendered["title"] = f"来自{label.strip() if usable(label) else '一位联系人'}的消息"
    return validate(rendered)


def switch_name(name):
    return "animation" if name in ANIMATIONS else name


def effect_settings(service, name="", operation="status"):
    """Store switches independently of worker availability and task retention."""
    import sqlite3
    from contextlib import closing

    name = switch_name(name)
    if name and name not in EFFECT_SWITCHES or operation not in {"on", "off", "status"}:
        raise ValueError("Unknown effect switch")
    path = service.store.path.with_name("effects.sqlite3")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS switches (name TEXT PRIMARY KEY, enabled INTEGER NOT NULL)")
        db.execute("BEGIN IMMEDIATE")
        state = dict(db.execute("SELECT name, enabled FROM switches"))
        legacy = ANIMATIONS.keys() & state.keys()
        if legacy:
            enabled = all(state.get(key, True) for key in legacy | {"animation"})
            db.execute("INSERT OR REPLACE INTO switches VALUES ('animation', ?)", (enabled,))
            db.executemany("DELETE FROM switches WHERE name = ?", [(key,) for key in legacy])
        if operation != "status":
            db.execute("INSERT OR REPLACE INTO switches VALUES (?, ?)", (name, operation == "on"))
        return dict(db.execute("SELECT name, enabled FROM switches"))


def check_enabled(service, name):
    if not hasattr(service, "store"):
        return
    state = effect_settings(service)
    if not state.get("", True) or not state.get(switch_name(name), True):
        raise EffectDisabledError("彩蛋总开关已关闭。" if not state.get("", True) else f"{EFFECTS[name]}已关闭。")


def manage(service, args):
    name = switch_name(args[0]) if len(args) == 2 else ""
    state = effect_settings(service, name, args[-1])
    names = [name] if name else EFFECT_SWITCHES
    lines = ["彩蛋总开关" + ("已开启" if state.get("", True) else "已关闭")]
    for key in names:
        enabled = state.get(key, True)
        status = "已开启" if enabled else "已关闭"
        if enabled and not state.get("", True):
            status += "（总开关关闭中，暂不可用）"
        lines.append(f"{EFFECT_SWITCHES[key]}（{key}）{status}")
    return "\n".join(lines)
