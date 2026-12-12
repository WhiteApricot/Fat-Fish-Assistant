"""Scoped chat preferences and persona instructions."""
from collections import OrderedDict
from copy import deepcopy
import json
from time import monotonic, time
from threading import Lock
import unicodedata

from fat_fish.communication.model import ChatKind
from fat_fish.core.identity import Role
from fat_fish.memory.experience import contains_secret
from fat_fish.persona.persona_settings import PERSONA_HELP, edit_persona, effective_notes


SHARED_ASSISTANT = "assistant"
FEATURES = {"naturalcommand": "自然语言指令", "webresearch": "联网搜索"}


def feature_enabled(config, name, scope):
    if name == "websearch":
        name = "webresearch"
    return config.get("global_features", {}).get(name, False) is True and config.get(name, {}).get(scope, True) is True


class ChatSettings:
    def __init__(self, path):
        self.path = path
        self.lock = Lock()
        self.persona_undo = OrderedDict()
        self.preference_undo = OrderedDict()

    def read(self):
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}

    def save(self, config):
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        temp.replace(self.path)

    def erase_principal(self, principal):
        with self.lock:
            config = self.read()
            for field in ("preferences", "webresearch", "websearch_sources", "naturalcommand", "private_persona_notes"):
                config.get(field, {}).pop(principal, None)
            for revisions in config.get("preference_revisions", {}).values():
                revisions.pop(principal, None)
            config.get("persona_entries", {}).pop("private:" + principal, None)
            config.get("external_interests", {}).get("user", {}).pop(principal, None)
            if self.path.exists():
                self.save(config)
            for entries in (self.persona_undo, self.preference_undo):
                for key in tuple(entries):
                    if key[0] == principal:
                        del entries[key]


    def configure_external_interest(self, kind, subject, action, topic, *, source, authorize):
        """Record explicit preferences in the existing persona configuration."""
        if kind not in {"user", "bot"} or not subject or action not in {
                "list", "on", "off", "add", "remove", "learn-on", "learn-off"} or (
                action.startswith("learn-") and kind != "bot"):
            raise ValueError("Invalid external interest change")
        if action in {"add", "remove"}:
            topic = unicodedata.normalize("NFKC", topic).strip().casefold()
            if not topic or len(topic.encode()) > 160 or any(ord(ch) < 32 for ch in topic) or contains_secret(topic):
                raise ValueError("Invalid interest topic")
        with self.lock:
            if not authorize():
                raise PermissionError("Interest scope revoked")
            config = self.read()
            scope = config.setdefault("external_interests", {}).setdefault(kind, {})
            key = SHARED_ASSISTANT if kind == "bot" else subject
            previous = scope.get(key, {"enabled": False, "revision": 0, "topics": {}})
            if action == "list":
                return previous
            settings = deepcopy(previous)
            if action == "add":
                if topic not in settings["topics"] and len(settings["topics"]) >= 50:
                    raise ValueError("Interest topic limit reached")
                settings["topics"][topic] = {"source": source, "origin": "explicit"}
                if topic in settings.get("dismissed", ()):
                    settings["dismissed"].remove(topic)
            elif action == "remove":
                settings["topics"].pop(topic, None)
                if kind == "bot":
                    settings["dismissed"] = list(dict.fromkeys((*settings.get("dismissed", ()), topic)))[-100:]
                    settings.get("observations", {}).pop(topic, None)
            elif action.startswith("learn-"):
                settings["learning"] = action == "learn-on"
            else:
                settings["enabled"] = action == "on"
            if settings != previous or key not in scope:
                settings["revision"] += 1
                scope[key] = settings
                self.save(config)
            return settings

    @staticmethod
    def external_interest_snapshot(config, kind, subject, *, purpose):
        if (kind, purpose) not in {("user", "recommendation"), ("bot", "exploration")}:
            raise PermissionError("External interest purpose mismatch")
        scope = config.get("external_interests", {}).get(kind, {})
        settings = scope.get(SHARED_ASSISTANT if kind == "bot" else subject, {})
        topics = tuple(settings.get("topics", {})) if settings.get("enabled") is True else ()
        return settings.get("revision", 0), topics

    @staticmethod
    def assistant_learning_enabled(config):
        profiles = config.get("external_interests", {}).get("bot", {})
        profile = profiles.get(SHARED_ASSISTANT, {})
        return profile.get("enabled") is True and profile.get("learning") is True

    def learn_assistant_interests(self, source, topics, *, authorize):
        """Promote repeated observations from independent, eligible public content.

        Automatic additions leave the authorization revision unchanged. Explicit
        owner changes, including disabling learning, invalidate queued snapshots.
        """
        from hashlib import sha256

        source = sha256(source.encode()).hexdigest()
        terms = {unicodedata.normalize("NFKC", term).strip().casefold() for term in topics
                 if isinstance(term, str) and 2 <= len(term.strip()) <= 36 and not contains_secret(term)
                 and "://" not in term and not any(ord(char) < 32 for char in term)}
        if not terms:
            return
        with self.lock:
            if not authorize():
                return
            config = self.read()
            scope = config.get("external_interests", {}).get("bot", {})
            previous = scope.get(SHARED_ASSISTANT, {})
            if previous.get("learning") is not True or previous.get("enabled") is not True:
                return
            settings = deepcopy(previous)
            signals = settings.setdefault("observations", {})
            pinned = settings.setdefault("topics", {})
            blocked = settings.setdefault("dismissed", [])
            observed_at = time()
            for term in sorted(terms)[:8]:
                if term in pinned:
                    if pinned[term].get("origin") == "learned" and pinned[term].get("source") != source:
                        pinned[term].update(last_seen=observed_at, source=source)
                    continue
                if term in blocked:
                    continue
                if term not in signals and len(signals) >= 64:
                    del signals[next(iter(signals))]
                observations = signals.setdefault(term, [])
                if source not in observations:
                    observations.append(source)
                if len(observations) < 2:
                    continue
                learned = {name: data for name, data in pinned.items() if data.get("origin") == "learned"}
                if len(learned) >= 12 or len(pinned) >= 50:
                    if not learned:
                        continue
                    oldest = min(learned, key=lambda name: learned[name].get("last_seen", 0))
                    del pinned[oldest]
                pinned[term] = {"origin": "learned", "last_seen": observed_at, "source": source}
                del signals[term]
            if settings != previous and authorize():
                scope[SHARED_ASSISTANT] = settings
                self.save(config)

    def external_interest_topics(self, kind, subject, *, purpose):
        return self.external_interest_snapshot(self.read(), kind, subject, purpose=purpose)[1]

    def prepare(self, event, message, admission):
        config = self.read()
        private = message.conversation.kind is ChatKind.PRIVATE
        subject = admission.principal_id
        group = "" if private else message.conversation.storage_key
        event.set_extra("_ffa_persona_notes", effective_notes(config, subject, group))
        if private:
            event.set_extra("_ffa_preference", config.get("preferences", {}).get(subject, "标准"))
        event.set_extra("_ffa_websearch_show_sources", config.get("websearch_sources", {}).get(group or subject, True))
        event.set_extra("_ffa_webresearch", lambda: feature_enabled(self.read(), "webresearch", group or subject))

    def latest_persona_undo(self, principal, room):
        with self.lock:
            for (actor, conversation, scope), entry in reversed(self.persona_undo.items()):
                if actor == principal and conversation == room and entry[0] > monotonic():
                    return entry[0] - 1800, "globalpersona" if scope == "global" else "persona"
        return None

    def undo_preference(self, command, message, admission, permissions, allowed):
        command = "webresearch" if command == "websearch" else command
        private = message.conversation.kind is ChatKind.PRIVATE
        trusted_local = not private and admission.trusted_room
        if not private and not permissions.can_manage_group_settings(admission):
            return "此操作需要本群管理权限。"
        room = message.conversation.storage_key
        key = admission.principal_id if private else room
        field = {"personal": "preferences", "groupsettings": "cooldowns"}.get(command, command)
        with self.lock:
            config = self.read()
            if command in FEATURES and (admission.role < Role.MEMBER and not trusted_local
                    or config.get("global_features", {}).get(command) is not True):
                return "当前无权修改此功能设置。"
            current = config.get(field, {}).get(key)
            undo_key = admission.principal_id, room, command
            entry = self.preference_undo.get(undo_key)
            if (not allowed() or not entry or monotonic() >= entry[0] or current != entry[2]
                    or entry[3] != config.get("preference_revisions", {}).get(field, {}).get(key)):
                return "权限或配置已变化，未覆盖现有状态。"
            if entry[1] is None:
                config[field].pop(key, None)
            else:
                config[field][key] = entry[1]
            config["preference_revisions"][field][key] += 1
            self.save(config)
            self.preference_undo.pop(undo_key)
            return f"已撤销最近的 {command} 操作，恢复了此前设置。"

    def latest_preference_undo(self, principal, room):
        with self.lock:
            for (actor, conversation, command), entry in reversed(self.preference_undo.items()):
                if actor == principal and conversation == room and entry[0] > monotonic():
                    return entry[0] - 1800, command
        return None

    def command(self, event, message, admission, permissions, allowed):
        words = message.text.strip().split(maxsplit=1)
        if not words:
            return None
        name = words[0].lower().removeprefix("/")
        name = "webresearch" if name == "websearch" else name
        if not words[0].startswith("/") or name not in {
            "persona", "privatepersona", "grouppersona", "globalpersona", "personal", "webresearch",
            "naturalcommand", "groupsettings",
        }:
            return None
        payload = words[1] if len(words) > 1 else ""
        private = message.conversation.kind is ChatKind.PRIVATE
        actor = admission.principal_id
        group = message.conversation.storage_key
        if (name in {"privatepersona", "personal"} and not private
                or name in {"grouppersona", "groupsettings"} and private):
            return "此指令不适用于当前会话。"
        if name == "globalpersona" and (not private or not permissions.is_global_admin(admission)):
            return "请在授权私聊中管理全局人格。"
        global_feature = name in FEATURES and payload.split()[:1] == ["global"]
        if global_feature and not permissions.is_global_admin(admission):
            return "只有主人和全局管理员可以设置全局开关。"
        if name in FEATURES and admission.role < Role.MEMBER and (private or global_feature or not admission.trusted_room):
            return "此操作需要普通成员权限。"
        if not private and not global_feature and not permissions.can_manage_group_settings(admission):
            return "此操作需要本群管理权限。"
        with self.lock:
            if not allowed():
                return "当前会话授权已变化。"
            config = self.read()
            if name == "webresearch" and payload.split()[:1] == ["sources"]:
                args = payload.split()[1:]
                values = config.setdefault("websearch_sources", {})
                key = actor if private else group
                if not args:
                    state = "开启" if values.get(key, True) else "关闭"
                    return f"当前会话网页检索来源显示：{state}。"
                if args not in (["on"], ["off"]):
                    return "用法：/websearch sources [on|off]"
                values[key] = args == ["on"]
                self.save(config)
                state = "开启" if values[key] else "关闭"
                return f"当前会话网页检索来源显示已{state}。"
            if name == "personal":
                values = config.setdefault("preferences", {})
                field, key = "preferences", actor
                if payload in {"", "status"}:
                    return "个人回复长度：" + values.get(actor, "标准") + "；/personal short|normal|detailed"
                lengths = {"short": "简短", "normal": "标准", "detailed": "详细",
                           "简短": "简短", "标准": "标准", "详细": "详细"}
                if payload not in lengths:
                    return "格式：/personal 简短|标准|详细"
                value = lengths[payload]
                result = "个人回复长度已设为 " + lengths[payload]
            elif name in FEATURES:
                label = FEATURES[name]
                public_name = "websearch" if name == "webresearch" else name
                global_values = config.get("global_features", {})
                if global_feature:
                    args = payload.split()[1:]
                    if not args:
                        state = "开启" if global_values.get(name) is True else "关闭"
                        return f"全局{label}：{state}。使用 /{public_name} global on|off。"
                    if args not in (["on"], ["off"]):
                        return f"用法：/{public_name} global [on|off]"
                    config.setdefault("global_features", {})[name] = args == ["on"]
                    self.save(config)
                    return f"已{'开启' if args == ['on'] else '关闭'}全局{label}。"
                if global_values.get(name) is not True:
                    return f"全局{label}已关闭。请联系主人或全局管理员开启。"
                values = config.setdefault(name, {})
                field = name
                key = actor if private else group
                if payload in {"", "help"}:
                    state = "开启" if values.get(key, True) else "关闭"
                    return f"当前会话{label}：{state}。使用 /{public_name} on|off。"
                if payload not in {"on", "off"}:
                    return f"用法：/{public_name} on|off"
                value = payload == "on"
                result = f"已保存当前会话的{label}设置：" + ("开启" if payload == "on" else "关闭")
            elif name == "groupsettings":
                values = config.setdefault("cooldowns", {})
                field, key = "cooldowns", group
                if not payload:
                    from fat_fish.participation.participation import DEFAULT_COOLDOWN
                    return (f"本群冷却秒数：{values.get(group, DEFAULT_COOLDOWN)}；"
                            f"/groupsettings cooldown {DEFAULT_COOLDOWN}（30至1800秒）")
                args = payload.split()
                if len(args) != 2 or args[0] not in {"cooldown", "冷却"} or not args[1].isdecimal() or not 30 <= int(args[1]) <= 1800:
                    return "格式：/groupsettings 冷却 120，范围30至1800秒"
                value = int(args[1])
                result = "已调整本群智能插话冷却"
            else:
                args = payload.split(maxsplit=1)
                if args == ["help"]:
                    return PERSONA_HELP.format(command=name)
                if args[:1] == ["edit"] and len(args) == 2:
                    args = ["edit", *args[1].split(maxsplit=1)]
                scope = "global" if name == "globalpersona" else ("private:" + actor if private else "group:" + group)
                if scope == "global":
                    target, field = config, "global_persona_notes"
                else:
                    target = config.setdefault("private_persona_notes" if private else "group_persona_notes", {})
                    field = actor if private else group
                entries = config.setdefault("persona_entries", {})
                prior = entries.get(scope)
                note = target.get(field, "")
                undo_key = actor, message.conversation.storage_key, scope
                if args == ["undo"]:
                    saved = self.persona_undo.get(undo_key)
                    if not saved or monotonic() >= saved[0] or prior != saved[3]:
                        return "没有可撤销的人格修改，或人格已被更新。"
                    _, previous, previous_note, _ = saved
                    target[field] = previous_note
                    entries[scope] = {
                        "rows": previous["rows"] if previous else [],
                        "note": previous_note,
                        "next_id": prior["next_id"],
                        "revision": prior["revision"] + 1,
                    }
                    self.save(config)
                    self.persona_undo.pop(undo_key)
                    event.set_extra("_ffa_persona_changed", True)
                    return "已恢复上一次修改前的人格要求。"
                entry, result = edit_persona(config, scope, note, args)
                if entry is None:
                    return result
                entry["revision"] = (prior or {}).get("revision", 0) + 1
                target[field] = entry["note"]
                entries[scope] = entry
                self.save(config)
                event.set_extra("_ffa_persona_changed", True)
                self.persona_undo[undo_key] = (monotonic() + 1800, deepcopy(prior), note, deepcopy(entry))
                self.persona_undo.move_to_end(undo_key)
                if len(self.persona_undo) > 512:
                    self.persona_undo.popitem(last=False)
                return result
            previous = values.get(key)
            if previous != value:
                values[key] = value
                revisions = config.setdefault("preference_revisions", {}).setdefault(field, {})
                revision = revisions.get(key, 0) + 1
                revisions[key] = revision
                self.save(config)
                undo_key = actor, group, name
                self.preference_undo[undo_key] = monotonic() + 1800, previous, value, revision
                self.preference_undo.move_to_end(undo_key)
                if len(self.preference_undo) > 512:
                    self.preference_undo.popitem(last=False)
            return result
