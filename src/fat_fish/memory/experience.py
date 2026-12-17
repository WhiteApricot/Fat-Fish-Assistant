"""Credential screening and meme delivery policy."""
import json
import re
import time
from collections import OrderedDict


def contains_secret(value):
    if isinstance(value, dict):
        return any((bool(re.fullmatch(r'password|passwd|token|api[_ -]?key|client[_ -]?secret|cookie|authorization|密码|口令|验证码|密钥|令牌', str(key), re.I)) and bool(item)) or contains_secret(item) for key,item in value.items())
    if isinstance(value, (list, tuple)):
        return any(contains_secret(item) for item in value)
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return bool(re.search(
        r'(?i)(?:sk-[a-z0-9_-]{12,}|gh[pousr]_[a-z0-9]{16,}|'
        r'-----BEGIN [\w ]*PRIVATE KEY-----|bearer\s+[a-z0-9._~-]{8,}|'
        r'eyJ[a-z0-9_-]+\.[a-z0-9_-]+\.[a-z0-9_-]+|'
        r'(?:密码|口令|验证码|密钥|令牌|password|passwd|token|api[_ -]?key|'
        r'client[_ -]?secret|cookie|authorization)["\x27]?\s*(?:是|为|[:：=]|\s)\s*\S+|'
        r'(?:密码|口令|验证码|密钥|令牌)[是为:：=\s]*[a-z0-9][a-z0-9_-]{2,})', text))


_SENSITIVE_PERSONAL = re.compile(
    r"过敏|病史|确诊|病历|用药|手术|残疾|怀孕|抑郁|焦虑症|精神科|"
    r"身份证|护照|手机号|电话号码|住址|家庭地址|银行卡|银行账号|性取向|"
    r"QQ号|QQ账号|微信号|飞书账号|\b(?:open_id|union_id|tenant_key)\b|"
    r"配偶|伴侣|我(?:的)?(?:父母|父亲|母亲|丈夫|妻子|儿子|女儿|男友|女友)|"
    r"\b(?:diagnos(?:ed|is)|allerg(?:y|ic)|medication|passport|phone number|home address)\b", re.I
)


def sensitive_information(text):
    """Conservative screening for unattended capture and provider submission."""
    return contains_secret(text) or bool(_SENSITIVE_PERSONAL.search(text))


def fit_summary(text, budget=1024):
    """Keep valid long answers within the card's UTF-8 budget, preferring complete sentences."""
    value = text.strip()
    if len(value.encode()) <= budget:
        return value
    if budget < 6:
        return ""
    head = value.encode()[:budget - 3].decode(errors="ignore").rstrip()
    stops = list(re.finditer(r"[。！？!?\n]|\.(?=\s)", head))
    if stops and stops[-1].end() >= len(head) // 3:
        return head[:stops[-1].end()].rstrip()
    return head + "…"


def meme_intent(text):
    requested = bool(re.search(r'(?:发|来|给|用|要|想看).{0,12}(?:表情|动图)', text) or text.strip()=='表情包')
    # '不要只用文字描述' requests an image; it does not forbid memes.
    preference = re.sub(r'(?:不要|别|不用)(?:只|仅)(?:用|发|输出|回复)?(?:纯)?文字(?:描述|回复)?', '', text)
    denied = bool(re.search(
        r'(?:不要|别|不用|不许|禁止)(?:再|给我|给|发|发送|用|配|附带|加|带|\s)*(?:任何)?(?:图片|图|动图|表情(?:包)?)'
        r'|(?:只|仅)(?:要|用|发|输出|回答|回复)?(?:纯)?文字|纯文字'
        r'|只(?:回答|输出)(?:数字|JSON)', preference, re.I))
    return requested, denied


class MemeCadence:
    def __init__(self, clock=time.monotonic):
        self.clock, self.sessions = clock, OrderedDict()

    def apply(self, event):
        selected = event.get_extra('found_emotions', [])
        if not selected:
            scope = event.unified_msg_origin
            if scope in self.sessions:
                last, skipped = self.sessions[scope]
                self.sessions[scope] = (last, skipped+1)
            return
        scope = event.unified_msg_origin
        now = self.clock()
        last, skipped = self.sessions.get(scope, (-1e9, 2))
        text = event.message_str
        requested, denied = meme_intent(text)
        requested = requested or bool(event.get_extra('_ffa_requested_meme_catalog', False))
        if not requested and event.get_extra('meme_manager_legacy_probability_hit') is False:
            return
        if denied or (not requested and (now-last < 45 or skipped < 2)):
            event.set_extra('found_emotions', [])
            event.set_extra('meme_manager_legacy_probability_hit', False)
            self.sessions[scope] = (last, skipped+1)
        else:
            event.set_extra('found_emotions', selected[:1])
            if requested:event.set_extra('meme_manager_legacy_probability_hit', True)
            self.sessions[scope] = (now, 0)
        self.sessions.move_to_end(scope)
        while len(self.sessions) > 512:
            self.sessions.popitem(last=False)
