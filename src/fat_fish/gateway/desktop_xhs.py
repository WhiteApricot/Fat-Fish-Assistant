"""Owner-only settings bridge. No account secrets, user interests or media are projected."""

import sqlite3

from fat_fish.communication.model import ChatKind
from fat_fish.core.identity import Role
from fat_fish.external_platform.dsh_bili_settings import _xhs_command
from fat_fish.external_platform.xhs_auth import Session, Unavailable
from fat_fish.external_platform.xhs_client import interpreter
from fat_fish.external_platform.xhs_interaction import InteractionLedger, Policy
from fat_fish.external_platform.xhs_interaction_evidence import native_id
from fat_fish.tasks.xhs_explore import ExploreStore


def snapshot(service, principal):
    root = service.root
    browser = bool(getattr(service, "browser", None))
    session = Session(root)
    installed = bool(browser) or interpreter(root).is_file()
    result = dict(enabled=service.enabled(), installed=installed, bound=False)
    if browser:
        result["runtime"] = "chromium"
        if not session.expected:
            return result
        account_raw = session.expected
    elif not session.path.is_file():
        return result
    else:
        account_raw = None
    try:
        account = native_id(account_raw if account_raw is not None else session.read()["account"])
        folder = root / account
        path = folder / "xhs-interaction.sqlite3"
        p = InteractionLedger(path, account).policy() if path.is_file() else Policy()
        schedule = (ExploreStore(folder, account).settings().get(principal)
                    if (folder / "explore.sqlite3").is_file() else None)
        result.update(bound=True, interaction=p.mode, revision=p.revision,
                      stranger_limit=p.stranger_limit, known_limit=p.known_limit,
                      auto_reply="reply" in p.automatic,
                      explore=bool(schedule and schedule.enabled),
                      explore_revision=schedule.revision if schedule else 0,
                      budget=schedule.budget if schedule else 3,
                      hour=schedule.hour if schedule else 12)
    except (ValueError, OSError, KeyError, TypeError, Unavailable, sqlite3.Error):
        result["unavailable"] = True
    return result


async def apply(gateway, runtime, message, admission, principal, request, outcome):
    if (request.section != "xhs" or not principal or admission.principal_id != principal
            or admission.role != Role.OWNER or message.conversation.kind is not ChatKind.PRIVATE):
        raise PermissionError("XHS management requires an active owner")
    # Recheck at dispatch as well as parse time, including manually constructed requests.
    command = request.command
    start = 1 if request.action in ("interaction", "explore") else 2
    if _xhs_command(request.action, list(command[start:])) != command:
        raise ValueError("Invalid XHS management command")
    try:
        text = await gateway.xhs.dispatch(runtime, message, admission, ("/xhs", *command), outcome)
    except (ValueError, OSError, KeyError, Unavailable, sqlite3.Error):
        outcome.code = "unavailable"
        return "小红书设置未确认，请复核主人授权、账号和当前设置。"
    if request.action == "status":
        outcome.code = "read"
    if request.action in ("enable", "disable"):
        outcome.applied = gateway.xhs.enabled() == (request.action == "enable")
        outcome.code = "applied" if outcome.applied else "rejected"
    return text
