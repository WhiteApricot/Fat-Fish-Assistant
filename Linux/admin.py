"""Manage one Linux deployment. Run via Linux/ffa.sh as its service account."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import tempfile

from fat_fish_management import instance as storage, manage
from fat_fish_management.dependencies import verify_linux_core_host
from fat_fish_management.lifecycle_lock import exclusive

BASE = Path("/opt/fat-fish-assistant")
STATE = Path("/var/lib/fat-fish-assistant")
INSTANCE = STATE / "instance"


def child(root, name):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", name):
        raise ValueError("Invalid local version or snapshot name")
    path = root / name
    if path.resolve() != path:
        raise ValueError("Expected an unlinked local directory")
    return path


def selected(record):
    path = Path(json.loads(record.read_text(encoding="utf8"))["release"])
    if path != child(BASE / "releases", path.name):
        raise ValueError("Release is outside this installation")
    storage.verify_release(path)
    return path


def sync_current():
    release = selected(INSTANCE / "instance.json")
    current = BASE / "current"
    if current.exists() and not current.is_symlink():
        raise ValueError("Refusing to replace a regular file or directory")
    pending = BASE / (".current-" + secrets.token_hex(6))
    pending.symlink_to(release, target_is_directory=True)
    pending.replace(current)


def configure(name):
    if selected(INSTANCE / "instance.json") != child(BASE / "releases", name):
        raise ValueError("Existing instance uses a different version. Use upgrade.")
    storage.require_verified_instance(INSTANCE)
    private = INSTANCE / "private"
    directory = private / "ffa-dsh-bili-settings"
    directory.mkdir(exist_ok=True, mode=0o700)
    panel = private / "panel.json"
    if not panel.exists():
        with panel.open("x", encoding="utf8") as stream:
            json.dump(dict(alias="云端实例", directory=str(directory), port=6210,
                           unit="fat-fish-core.service"), stream)
    config = json.loads(panel.read_text(encoding="utf8"))
    if (config.get("unit") != "fat-fish-core.service" or
            config.get("directory") != str(directory) or directory.resolve() != directory):
        raise ValueError("Existing panel configuration does not target this instance")
    # Existing unit-only deployments can rerun configure after updating the source.
    controls = {"python": str(BASE / "runtime/venv/bin/python"),
                "controls": str(BASE / "source/fat_fish_management/desktop_controls.py")}
    if any(config.get(name, value) != value for name, value in controls.items()):
        raise ValueError("Unexpected panel controls")
    if not controls.items() <= config.items():
        from fat_fish_management.desktop_platforms import publish_json
        publish_json(panel, {**config, **controls})
    password = STATE / "panel.env"
    if not password.exists():
        with password.open("x", encoding="ascii") as stream:
            stream.write("FFA_PANEL_PASSWORD=" + secrets.token_urlsafe(32) + "\n")
    if password.is_symlink() or password.stat().st_mode & 0o077:
        raise ValueError("Expected a private panel.env file with mode 0600")
    sync_current()


def snapshot(release):
    name = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + secrets.token_hex(4)
    path = child(STATE / "backups", name)
    storage._backup_locked(INSTANCE, path)
    with tempfile.TemporaryDirectory(dir=STATE) as scratch:
        storage.restore(path, Path(scratch) / "check", release)
    (path / "verified-release").write_text(release.name, encoding="utf8")
    print("Verified backup:", name, flush=True)


def restore(name):
    path = child(STATE / "backups", name)
    release = child(BASE / "releases", (path / "verified-release").read_text(encoding="utf8"))
    destination = child(STATE / "restored", name)
    storage.restore(path, destination, release)
    print("Isolated restore; not activated:", destination)


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("configure", "restore", "upgrade"):
        commands.add_parser(action).add_argument("name")
    for action in ("diagnose", "backup", "rollback", "recover-upgrade"):
        commands.add_parser(action)
    args = parser.parse_args()
    os.umask(0o077)
    verify_linux_core_host()
    if args.action == "diagnose":
        release = selected(INSTANCE / "instance.json")
        print(json.dumps(dict(sqlite=sqlite3.sqlite_version, release=release.name,
                              current_matches=(BASE / "current").resolve() == release)))
        return
    with exclusive(INSTANCE, ".start-lock"):
        if args.action == "recover-upgrade":
            if (INSTANCE / "private/upgrade-journal.json").exists():
                manage.recover_upgrade(INSTANCE)
            sync_current()
            return
        with exclusive(INSTANCE):
            if args.action == "configure":
                configure(args.name)
                return
            if args.action == "restore":
                restore(args.name)
                return
            previous = selected(INSTANCE / "instance.json")
            if args.action == "backup":
                snapshot(previous)
                return
            if args.action == "upgrade":
                target = child(BASE / "releases", args.name)
                storage.verify_release(target)
            else:
                target = selected(INSTANCE / "private/previous-release.json")
            if target == previous:
                raise ValueError("Release already active")
            snapshot(previous)
            manage._activate_locked(INSTANCE, target)
            sync_current()
            print("Selected release:", target.name, flush=True)


if __name__ == "__main__":
    main()
