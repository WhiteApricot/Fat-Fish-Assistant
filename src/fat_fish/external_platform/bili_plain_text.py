"""Render common model Markdown as readable Bilibili plain text."""
import re


_TABLE_DIVIDER = re.compile(r"\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*")
_FENCE = re.compile(r"^\s*(?:`{3,}|~{3,})\s*[\w+-]*\s*$")
_RULE = re.compile(r"\s*(?:-{3,}|\*{3,}|_{3,}|={3,})\s*")
_INLINE_LINK = re.compile(r"(!?)\[([^\]\n]+)\]\((https?://[^\s)]+)\)")
_EMPHASIS = re.compile(r"(\*\*|__|~~|`)(?=\S)([^\n]+?)(?<=\S)\1")
_ITALIC = re.compile(r"(?<!\w)(\*|_)(?=\S)([^*\n]+?)(?<=\S)\1(?!\w)")


def bili_plain_text(text):
    source = text.splitlines()
    lines = []
    table = False
    for index, line in enumerate(source):
        if _FENCE.fullmatch(line) or _RULE.fullmatch(line):
            continue
        if _TABLE_DIVIDER.fullmatch(line):
            table = True
            continue
        next_is_divider = index + 1 < len(source) and _TABLE_DIVIDER.fullmatch(source[index + 1])
        if (table or next_is_divider) and "|" in line:
            line = " · ".join(part.strip() for part in line.strip().strip("|").split("|"))
        else:
            table = False
        line = re.sub(r"^\s{0,3}(?:#{1,6}\s+|>\s*)", "", line)
        line = re.sub(r"^\s*[-+*]\s+", "· ", line)
        line = re.sub(r"^(\s*\d+)[.)]\s+", r"\1、", line)
        line = _INLINE_LINK.sub(lambda match: match[2] if match[1] else f"{match[2]}（{match[3]}）", line)
        line = _EMPHASIS.sub(r"\2", line)
        lines.append(_ITALIC.sub(r"\2", line))
    return "\n".join(lines).strip()


def bili_join_chat_lines(text):
    """Join chat segments into one message without flattening sentence boundaries."""
    lines = [" ".join(line.split()) for line in bili_plain_text(text).splitlines() if line.strip()]
    if not lines:
        return ""
    result = [lines[0]]
    for left, right in zip(lines, lines[1:]):
        boundary = left.rstrip("”’））》」』】\"'")
        if boundary.endswith((".", "!", "?", ",", ":", ";")):
            result.append(" ")
        elif not boundary.endswith(("。", "！", "？", "，", "、", "；", "：", "…", "～")):
            result.append("。")
        result.append(right)
    return "".join(result)
