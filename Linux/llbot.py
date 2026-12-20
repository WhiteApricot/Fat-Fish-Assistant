"""Optional LLBot CLI package and user-service launcher for Ubuntu x86-64."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import zipfile

from fat_fish_management.errors import Fault
from fat_fish_management.llbot import LLBOT_ARGS, check_install, direct_environment

STATE = Path("/var/lib/fat-fish-assistant")
INSTANCE = STATE / "instance"
AUTH = INSTANCE / "private/llbot-auth.txt"
DIST = STATE / "llbot-9.0.13"
NODE = "/usr/local/bin/node"
DIGEST = "a628e6c4b6a786c7658b3338903bad8703d1e85e64e4b1e3b5d738d4c07e9bbd"


def prepare(archive, destination):
    # Only the exact published CLI archive is accepted. Do not overwrite a login.
    if destination.exists() or destination.is_symlink():
        raise ValueError("Existing distribution")
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != DIGEST:
            raise ValueError("Unexpected LLBot archive")
        with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
            directory = Path(tmp) / "dist"
            with zipfile.ZipFile(stream) as package:
                package.extractall(directory)
            app = directory / "bin/llbot"
            meta = json.loads((app / "package.json").read_bytes())
            if meta.get("version") != "9.0.13" or not (app / "llbot.js").is_file():
                raise ValueError("Incorrect distribution")
            data = app / "data"
            data.mkdir(mode=0o700)
            with (data / "webui_token.txt").open("x", encoding="ascii") as out:
                out.write(secrets.token_urlsafe(24))
            directory.rename(destination)


def environment():
    if AUTH.is_symlink() or not AUTH.is_file() or AUTH.stat().st_mode & 0o077:
        raise ValueError("Expected a private LLBot credential")
    return direct_environment(INSTANCE, AUTH)


def bind(instance, bot_id):
    """Create only the missing listener, leaving model and other platforms intact."""
    from fat_fish_management.configure_onebot import configure
    from fat_fish_management.desktop_platforms import publish_json
    from fat_fish_management.lifecycle_lock import exclusive
    from fat_fish_management.onebot_config import QQ_ADAPTERS

    if not re.fullmatch("[1-9][0-9]*", bot_id):
        raise ValueError("Invalid QQ identity")
    private = instance / "private"
    native = instance / "data/cmd_config.json"
    token = private / "onebot-token.txt"
    identity = private / "bot-identity.json"
    routes = private / "ffa-communication.json"
    with exclusive(instance, ".start-lock"), exclusive(instance):
        if any((private / name).exists() for name in
               ("RUNNING", "DIRTY", "MIGRATED-OUT.json", "upgrade-journal.json")):
            raise ValueError("Stop before binding")
        if any(path.resolve() != path.absolute() for path in (native, token, identity, routes)):
            raise ValueError("Linked configuration")
        if identity.exists() and json.loads(identity.read_bytes()).get("bot_id") != bot_id:
            raise ValueError("Another QQ identity")
        expected = dict(provider="astrbot", platform="qq", instance="feiyu-onebot", bot=bot_id)
        communication = json.loads(routes.read_bytes())
        qq = [r for r in communication["providers"] if r.get("platform") == "qq"]
        if communication.get("schema") != 2 or (qq and (len(qq) != 1 or
                not expected.items() <= qq[0].items())):
            raise ValueError("Another QQ route")
        config = json.loads(native.read_bytes())
        rows = config.setdefault("platform", [])
        if not any(row.get("id") == "feiyu-onebot" or row.get("type") in QQ_ADAPTERS for row in rows):
            if not token.exists():
                with token.open("x", encoding="ascii") as stream:
                    stream.write(secrets.token_hex(32))
            value = token.read_text(encoding="utf8").strip()
            if not value:
                raise ValueError("Missing OneBot token")
            rows.append(dict(id="feiyu-onebot", type="aiocqhttp", enable=True,
                             ws_reverse_host="127.0.0.1", ws_reverse_port=6199,
                             ws_reverse_token=value))
            publish_json(native, config)
    configure(instance, bot_id)


def register_panel(instance, enabled):
    from fat_fish_management.desktop_platforms import publish_json
    panel = instance / "private/panel.json"
    cfg = json.loads(panel.read_bytes())
    if panel.is_symlink() or cfg.get("unit") != "fat-fish-core.service":
        raise ValueError("Unexpected panel config")
    if enabled:
        cfg["llbotUnit"] = "ffa-llbot.service"
        cfg["llbotHome"] = str(DIST)
    else:
        cfg.pop("llbotUnit", None)
        cfg.pop("llbotHome", None)
    publish_json(panel, cfg)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("bind").add_argument("bot_id")
    commands.add_parser("prepare").add_argument("archive", type=Path)
    commands.add_parser("start")
    commands.add_parser("check")
    commands.add_parser("attach")
    commands.add_parser("detach")
    args = parser.parse_args()
    if args.action == "bind":
        bind(INSTANCE, args.bot_id)
        print("已配置本机 OneBot 监听和机器人账号。")
        return
    if args.action in ("attach", "detach"):
        if args.action == "attach":
            environment()
        register_panel(INSTANCE, args.action == "attach")
        return
    if args.action == "start":
        from fat_fish_management.onebot_config import listener
        if listener(json.loads((INSTANCE / "data/cmd_config.json").read_bytes())) is None:
            return  # Disabled in the panel. Do not trigger a systemd restart loop.
    env = environment()
    if args.action == "prepare":
        prepare(args.archive, DIST)
        return
    app = DIST / "bin/llbot"
    if args.action == "check":
        check_install(INSTANCE, app / "data/instances/default", AUTH)
        from fat_fish_management.connection_health import read_connection
        health = read_connection(INSTANCE)
        if not all(health.get(k) is True for k in
                   ("core_loaded", "connected", "qq_online", "onebot_ready", "identity_matches")):
            raise ValueError("QQ not ready")
        print("LLBot 连接配置、QQ 在线状态与机器人身份已核对。")
        return
    os.chdir(app)
    for key in ("HOME", "PATH", "LANG", "XDG_RUNTIME_DIR"):
        if key in os.environ:
            env[key] = os.environ[key]
    os.execve(NODE, [NODE, "llbot.js", *LLBOT_ARGS], env)


if __name__ == "__main__":
    try:
        main()
    except (Fault, KeyError, TypeError, ValueError, RuntimeError, AttributeError, OSError, zipfile.BadZipFile):
        raise SystemExit("LLBot 检查未通过，请检查发行包、私有令牌权限、账号、反向连接及登录状态。") from None
