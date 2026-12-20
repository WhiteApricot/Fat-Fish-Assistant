"""Privileged socket service. No shell, client paths, credentials or arbitrary flags."""
import fcntl
import grp
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
import tempfile
import time

STORE = Path("/etc/fat-fish/tls")
STATE = Path("/var/lib/ffa-panel-cert")
CERTBOT = "/opt/ffa-certbot/bin/certbot"
LIVE = Path("/etc/letsencrypt/live")


def address(host):
    if not isinstance(host, str) or len(host) > 253:
        raise ValueError()
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host):
            raise ValueError() from None
        return ["-d", host]
    if not ip.is_global or ip.is_multicast or str(ip) != host or "%" in host:
        raise ValueError()
    return ["--preferred-profile", "shortlived", "--ip-address", host]


def put(file, value):
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=file.parent, delete=False) as out:
            temp = Path(out.name)
            out.write(value)
            out.flush()
            os.fsync(out.fileno())
            if file.parent == STORE:
                os.fchown(out.fileno(), 0, grp.getgrnam("fatfish").gr_gid)
                os.fchmod(out.fileno(), 0o640)
        os.replace(temp, file)
    finally:
        if temp:
            temp.unlink(missing_ok=True)


def lineage(host):
    return "fat-fish-" + hashlib.sha256(host.encode("ascii")).hexdigest()[:24]


def command(host, action):
    target = address(host)
    common = ["--non-interactive", "--cert-name", lineage(host)]
    if action == "issue":
        return [CERTBOT, "certonly", "--standalone", "--agree-tos", "--register-unsafely-without-email",
                "--keep-until-expiring", *common, *target]
    if action in ("renew", "timer", "dry-run"):
        return [CERTBOT, "renew", *common, "--no-random-sleep-on-renew",
                *(["--dry-run"] if action == "dry-run" else [])]
    raise ValueError()


def publish(host):
    source = LIVE / lineage(host)
    cert, key = source / "fullchain.pem", source / "privkey.pem"
    ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert, key)
    # Readers follow one atomic generation change, never a user-supplied destination.
    generation = STORE / ("bundle-" + lineage(host) + "-" + hashlib.sha256(cert.read_bytes()).hexdigest()[:16])
    generation.mkdir(exist_ok=True, mode=0o700)
    os.chown(generation, 0, grp.getgrnam("fatfish").gr_gid)
    os.chmod(generation, 0o750)
    for f in (cert, key):
        dest = generation / f.name
        if dest.exists() and dest.read_bytes() == f.read_bytes():
            continue
        put(dest, f.read_bytes())
        os.chown(dest, 0, grp.getgrnam("fatfish").gr_gid)
        os.chmod(dest, 0o640)
    link = STORE / ".next"
    link.unlink(missing_ok=True)
    link.symlink_to(generation.name)
    os.replace(link, STORE / "current")
    for old in STORE.glob("bundle-fat-fish-*"):
        if old != generation and not old.is_symlink() and old.is_dir():
            for name in ("privkey.pem", "fullchain.pem"):
                (old / name).unlink(missing_ok=True)
            old.rmdir()


def execute(request):
    action = request["action"]
    config = STATE / "selected"
    selected = config.read_text().strip() if config.is_file() else None
    if action in ("timer", "dry-run"):
        if not selected:
            return "idle"
        host = selected
    else:
        host = request["host"]
        if action == "issue":
            if request.get("agree") is not True:
                raise ValueError()
        elif action != "renew" or host != selected:
            raise ValueError()
    argv = command(host, action)
    if action in ("issue", "renew"):
        stamp = STATE / "manual"
        if stamp.exists() and time.time() - stamp.stat().st_mtime < 60:
            return "cooldown"
        stamp.touch(mode=0o600)
    try:
        proc = subprocess.run(argv, cwd="/", timeout=240, env={"HOME": "/root", "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
                              "LANG": "C.UTF-8"}, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT)
        if proc.returncode:
            return "failed"
        if action != "dry-run":
            publish(host)
            put(config, host.encode())
        return "ready"
    except (OSError, subprocess.TimeoutExpired):
        return "failed"


def main():
    os.umask(0o077)
    interactive = len(sys.argv) == 1
    result = "failed"
    try:
        if interactive:
            import signal
            signal.alarm(5)
            request = json.loads(sys.stdin.buffer.readline(1024))
            signal.alarm(0)
            if not isinstance(request, dict) or request.get("action") not in ("issue", "renew"):
                raise ValueError()
        else:
            if sys.argv[1] not in ("timer", "dry-run"):
                raise ValueError()
            request = {"action": sys.argv[1]}
        with (STATE / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = execute(request)
            if result in ("ready", "failed") and request["action"] != "dry-run":
                put(STORE / "status.json", json.dumps({"status": result, "at": int(time.time()*1000),
                    "action": request["action"]}).encode())
    except (OSError, KeyError, ValueError, TypeError):
        result = "failed"
    print(json.dumps({"status": result}), flush=True)
    if result == "failed":
        sys.exit(1)


if __name__ == "__main__":
    main()
