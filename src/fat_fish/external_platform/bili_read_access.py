"""Choose the bot session for public reads; never downgrade a failed verification."""
import os
from pathlib import Path
import re
import subprocess
import threading
import time

_lock = threading.Lock()
_cached = None


class VerificationError(ValueError):
    """Only expose a fixed error category, never the provider response."""

    def __init__(self, code="tool_unavailable"):
        self.code = code
        super().__init__("Bilibili verification unavailable")


def _settings():
    cli, profile, account, disabled = (os.environ.get("FFA_BILI_" + key, "") for key in
                                       ("WHALE_CLI", "WHALE_PROFILE_DIR", "BOT_UID", "RUNTIME_DISABLED"))
    if disabled == "1":
        raise ValueError("Bilibili disabled")
    if not profile:
        return None
    home = Path(profile)
    if not home.is_absolute():
        raise ValueError("Invalid Bilibili profile")
    try:
        stat = (home / ".bili-ai" / "credentials.json").stat()
    except FileNotFoundError:
        return None
    if (not re.fullmatch(r"[1-9][0-9]{0,23}", account) or not Path(cli).is_absolute()
            or Path(cli).name != "bili.mjs" or not Path(cli).is_file()):
        raise ValueError("Cannot verify Bilibili account")
    return cli, home, account, stat.st_mtime_ns, stat.st_size, stat.st_ino


def read_access():
    """Call in a worker thread. Unknown status, mismatch and rate limiting fail closed."""
    mode = _verified_mode()
    if mode == "anonymous" and os.getenv("FFA_BILI_REQUIRE_AUTHENTICATED") == "1":
        raise VerificationError("bot_auth")
    return mode


def _verified_mode():
    from fat_fish.integrations.bilibili_read import _run_read_process, whale_tool_environment

    global _cached
    with _lock:
        settings = _settings()
        if settings is None:
            _cached = None
            return "anonymous"
        if _cached and settings == _cached[0] and time.monotonic() < _cached[1]:
            return _cached[2]
        cli, home, uid = settings[:3]
        tool = Path(cli).parent
        try:
            result = _run_read_process(
                ["node", str(Path(__file__).with_name("bili_search.mjs")), str(tool), uid, "login-status"],
                cwd=tool, env=whale_tool_environment(home), timeout=10)
        except subprocess.TimeoutExpired as exc:
            raise VerificationError("tool_timeout") from exc
        if settings != _settings() or result.returncode:
            raise VerificationError()
        if result.stdout not in {b"verified", b"bot_auth"}:
            if result.stdout in {b"bot_mismatch", b"rate_limited", b"action_required", b"platform_rejected"}:
                raise VerificationError(result.stdout.decode("ascii"))
            raise VerificationError()
        mode = "authenticated" if result.stdout == b"verified" else "anonymous"
        _cached = (settings, time.monotonic() + (60 if mode == "authenticated" else 10), mode)
        return mode


def discovery_environment(scratch):
    """Discovery bridges bind the same bot again immediately before sending a cookie."""
    from fat_fish.integrations.bilibili_read import whale_public_tool_environment, whale_tool_environment

    if read_access() == "anonymous":
        return whale_public_tool_environment(scratch)
    profile = os.getenv("FFA_BILI_WHALE_PROFILE_DIR", "")
    uid = os.getenv("FFA_BILI_BOT_UID", "")
    if not Path(profile).is_absolute() or not re.fullmatch(r"[1-9][0-9]{0,23}", uid):
        raise VerificationError()
    return {**whale_tool_environment(profile), "FFA_DISCOVERY_READER_UID": uid}
