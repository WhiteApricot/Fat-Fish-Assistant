"""Offline review of native capabilities and deterministic command alias proposals.

No generated code, permissions, config values or network requests.
"""
import hashlib
import json
from pathlib import Path

from fat_fish_management.plugin_inventory import atomic_json, identifier, inventory


def draft(instance, row):
    release = Path(json.loads((instance / "instance.json").read_bytes())["release"])
    release_hash = hashlib.sha256((release / "payload-manifest.json").read_bytes()).hexdigest()
    return {**({"data_bindings": row["data_bindings"], "input_digest": row["input_digest"]}
               if row.get("data_bindings") else {}),
            **({"route_digest": row["route_digest"]} if row.get("route_digest") else {}),
            **({"managed_services": row["managed_services"]} if row.get("managed_services") else {}),
            **({"adjustment": row["adjustment"]} if row.get("adjustment") else {}),
            "schema": 1, "plugin": identifier(row["name"]), "sha256": row["sha256"],
            "astrbot": row["host"], "release": release_hash, "version": row["version"],
            "review": row["review"], "aliases": row["aliases"]}


def approval_path(instance, row):
    digest = row["sha256"]
    if len(digest) != 64 or not all(c in "0123456789abcdef" for c in digest):
        raise ValueError("插件摘要不合法")
    return instance / "private" / f"plugin-review-{identifier(row['name'])}-{digest}.json"


def forget(instance, name):
    from fat_fish_management.plugin_review import _advice, _path
    _path(instance, name).unlink(missing_ok=True)
    _advice(instance, name).unlink(missing_ok=True)
    for feedback in (instance / "private").glob(f"plugin-feedback-{identifier(name)}-*.json"):
        feedback.unlink()
    for path in (instance / "private").glob(f"plugin-review-{identifier(name)}-*.json"):
        path.unlink()



def approve(instance, row, expected, evidence=None):
    if row["sha256"] != expected or not (row["review"] or row["aliases"]):
        raise ValueError("包摘要不符或无需审核")
    proposal = draft(instance, row)
    if proposal.get("adjustment"):
        from fat_fish_management.plugin_review import _request, verified_plan, automatic_names
        data = _request(instance, row["name"], expected)
        if data["proposal"] != proposal or not verified_plan(data):
            raise UnavailablePlan()
    if row["aliases"] and not (proposal.get("adjustment") and automatic_names(data) and evidence is None):
        # Only the exact namespace substitution produced by the scanner can be authorized.
        if not evidence or evidence != {
            "proposal": proposal, "reproduced": True, "native_settings_insufficient": True,
            "isolated_pass": True, "combined_pass": True, "permissions_unchanged": True,
        }:
            raise ValueError("命令别名需要与当前提案一致的隔离复现、原生设置、组合测试和权限核验记录")
    atomic_json(approval_path(instance, row), proposal)
    return proposal


class UnavailablePlan(ValueError):
    public_message = ("肥鱼助手已阻止安装：DeepSeek Harness 未能确认兼容方案。"
                      "请检查服务状态后重试，不能直接批准。")

    def __init__(self):
        super().__init__(self.public_message)


class PendingReview(ValueError):
    """Raised only after persisting a reviewable proposal and its summary."""

    def __init__(self, row):
        from fat_fish_management.plugin_review import SERVICE_NOTICE
        from fat_fish_management.plugin_effects import effects, HIGH_RISK, MESSAGES, OVERRIDE, verified_conflicts
        risks = effects(row) & OVERRIDE.keys()
        if verified := verified_conflicts(row):
            reason = "已拒绝自动安装。" + "".join(HIGH_RISK[k] for k in sorted(verified))
            reason += "建议不要安装。如仍要安装，请自行承担后果。"
        elif risks:
            reason = MESSAGES[sorted(risks)[0]] + "请核对风险后决定是否继续。"
        elif row.get("adjustment") == "managed_service":
            reason = "为了避免关闭电脑上正在运行的程序，" + SERVICE_NOTICE
        elif row.get("aliases"):
            reason = "有指令与现有功能重名，请核对更改后的用法。"
        else:
            reason = "请查看这个版本的安装说明。"
        self.public_message = (f"肥鱼助手暂停安装：{reason}请在肥鱼助手管理面板 → 插件中心 → "
                               "市场插件审核中确认。批准后自动继续安装。")
        super().__init__(self.public_message + " 也可使用 plugin-inspect 和 plugin-approve。")


def request_review(instance, row):
    """Save only a local summary. Never turn a dashboard read into approval."""
    try:
        require_review(instance, row)
    except ValueError:
        from fat_fish_management.plugin_review import remember
        remember(instance, row)
        proposal = draft(instance, row)
        summary = {
            "plugin": proposal["plugin"], "sha256": proposal["sha256"],
            "release": proposal["release"], "aliases": len(proposal["aliases"]),
            "checks": sorted({item["capability"] for item in row["review"]}),
        }
        atomic_json(instance / "private/plugin-last-review.json", summary)
        raise PendingReview(row)


def review_summary(instance):
    try:
        row = json.loads((instance / "private/plugin-last-review.json").read_bytes())
        if not isinstance(row, dict) or set(row) != {"plugin", "sha256", "release", "aliases", "checks"}:
            return None
        identifier(row["plugin"])
        if any(not isinstance(row[key], str) or len(row[key]) != 64 or
               any(c not in "0123456789abcdef" for c in row[key]) for key in ("sha256", "release")):
            return None
        if (not isinstance(row["checks"], list) or type(row["aliases"]) is not int
                or not all(isinstance(k, str) and k.isidentifier() for k in row["checks"])):
            return None
        # The last notification survives uninstall. Only a live request is actionable.
        from fat_fish_management.plugin_review import _request
        proposal = _request(instance, row["plugin"], row["sha256"])["proposal"]
        if row["release"] != proposal["release"]:
            return None
        if approval_path(instance, {"name": row["plugin"], "sha256": row["sha256"]}).exists():
            return None
        return {key: row[key] for key in ("plugin", "sha256", "aliases", "checks")}
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return None


def require_review(instance, row):
    if not (row.get("review") or row.get("aliases")):
        return
    path = approval_path(instance, row)
    if not path.exists() or json.loads(path.read_bytes()) != draft(instance, row):
        raise ValueError("请在 DeepSeek Harness 的肥鱼助手设置中复核后重新安装，或使用 plugin-inspect 和 plugin-approve")


def aliases(instance, name, module=None):
    # During first load the installation receipt is still pending.
    journal = instance / "private/plugin-journal.json"
    row = None
    if journal.exists():
        pending = json.loads(journal.read_bytes())
        if pending["name"] == name:
            row = pending["candidate"]
    if row is None:
        row = inventory(instance).get(name)
    if row and row.get("data_bindings"):
        from fat_fish_management import plugin_data_plan
        require_review(instance, row)
        plugin_data_plan.apply(instance, name, row, module)
    if row and row.get("adapter") == "data_directory":
        from fat_fish_management.plugin_storage_adapter import apply
        require_review(instance, row)
        apply(instance, instance / "data/plugins" / name, row, module)
    if row and row.get("aliases"):
        require_review(instance, row)
        return row["aliases"]
    return {}


def _refresh_group(group, group_type, command_type):
    # AstrBot stores a copy of the full parent paths on every leaf.
    parents = group.get_complete_command_names()
    for child in group.sub_command_filters:
        if type(child) is group_type:
            child._cmpl_cmd_names = None
            _refresh_group(child, group_type, command_type)
        elif type(child) is command_type:
            child.parent_command_names = list(parents)
            child._cmpl_cmd_names = None


def apply_aliases(handler, mapping, command_type):
    for event_filter in handler.event_filters:
        if type(event_filter) is command_type:
            if any(getattr(event_filter, "parent_command_names", ())):
                continue
            field = "command_name"
        elif hasattr(event_filter, "sub_command_filters"):
            from astrbot.core.star.filter.command_group import CommandGroupFilter

            if type(event_filter) is not CommandGroupFilter or event_filter.parent_group is not None:
                continue
            field = "group_name"
        else:
            continue
        old = getattr(event_filter, field)
        if old in mapping or mapping.keys() & set(event_filter.alias):
            event_filter._ffa_original_names = {
                mapping[key]: key for key in (old, *event_filter.alias) if key in mapping
            }
            new = mapping.get(old, old)
            setattr(event_filter, field, new)
            # Decorator arguments can be shared across handlers. Do not mutate
            # the plugin's original set or propagate changes to other filters.
            event_filter.alias = {mapping.get(a, a) for a in event_filter.alias} - {new}
            event_filter._cmpl_cmd_names = None
            if field == "group_name":
                _refresh_group(event_filter, type(event_filter), command_type)
