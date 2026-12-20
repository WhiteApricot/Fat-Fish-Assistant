"""Local transport preferences and operator-mediated pairing, independent of the chat host."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import tempfile
import time
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from .pairing import unprotect, protect


def write_private(path, data):
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
            temp = Path(f.name)
            f.write(json.dumps(data, ensure_ascii=False, indent=2).encode())
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    finally:
        if temp:
            temp.unlink(missing_ok=True)


def preferences(mode, alias, port):
    if mode not in ("local", "ssh", "forward") or type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError("invalid connection mode or port")
    if mode == "ssh" and (not isinstance(alias, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", alias)):
        raise ValueError("invalid OpenSSH profile")
    return {"mode": mode, "alias": alias if mode == "ssh" else "", "port": port}


def selected(config):
    url = urlsplit(config["url"])
    prefs = config.get("connection", {})
    return preferences(prefs.get("mode", "local"), prefs.get("alias", ""), prefs.get("port", url.port))


def endpoint(config):
    original = config["url"]
    prefs = selected(config)
    if prefs["mode"] == "local":
        return config
    url = urlsplit(original)
    if original != f"wss://127.0.0.1:{url.port}/work/v1/connect":
        raise ValueError("invalid paired endpoint")
    return dict(config, url=f"wss://127.0.0.1:{prefs['port']}/work/v1/connect")


def ssh_args(config):
    prefs = selected(config)
    if prefs["mode"] != "ssh":
        return None
    endpoint(config)
    remote = urlsplit(config["url"]).port
    exe = Path(os.environ["SystemRoot"]) / "System32/OpenSSH/ssh.exe"
    return [str(exe), "-N", "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
            "-oExitOnForwardFailure=yes", "-oServerAliveInterval=20", "-oServerAliveCountMax=3",
            "-oConnectTimeout=10", "-oForwardAgent=no", "-oForwardX11=no",
            "-L", f"127.0.0.1:{prefs['port']}:127.0.0.1:{remote}", prefs["alias"]]


async def tunnel(config):
    args = ssh_args(config)
    while args:
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                *args, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL, creationflags=0x08000000)
            await process.wait()
        except OSError:
            pass
        finally:
            if process is not None and process.returncode is None:
                process.terminate()
                await process.wait()
        await asyncio.sleep(5)


def request(config, destination, *, encrypt=protect):
    if config.exists() or destination.exists() or config.resolve() == destination.resolve():
        raise ValueError("use an empty profile")
    config.parent.mkdir(parents=True, exist_ok=True)
    nonce = str(uuid4())
    token = secrets.token_urlsafe(32).encode("ascii")
    credential = config.parent / ("pairing-" + nonce + ".dpapi")
    payload = dict(version=1, request_id=nonce, token_sha256=hashlib.sha256(token).hexdigest(),
                   expires=int(time.time()) + 600)
    with credential.open("xb") as out:
        out.write(encrypt(token))
    try:
        with destination.open("x", encoding="utf-8") as out:
            json.dump(payload, out)
    except BaseException:
        credential.unlink()
        raise


def complete(config, source, *, decrypt=unprotect):
    if config.exists() or source.stat().st_size > 16384:
        raise ValueError("invalid pairing response")
    data = json.loads(source.read_text(encoding="utf-8-sig"))
    nonce, port = data["request_id"], data["port"]
    if (data["version"] != 1 or str(UUID(nonce)) != nonce or type(data["expires"]) is not int
            or not 0 < data["expires"] - time.time() <= 600 or not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", data["worker_id"])):
        raise ValueError("pairing expired or invalid")
    prefs = preferences("forward", "", port)
    folder = config.resolve().parent
    credential = folder / ("pairing-" + nonce + ".dpapi")
    if hashlib.sha256(decrypt(credential.read_bytes())).hexdigest() != data["token_sha256"]:
        raise ValueError("wrong pairing request")
    pem = data["certificate"]
    if pem.count("-----BEGIN") != 1:
        raise ValueError("expected one certificate")
    ssl.create_default_context(cadata=pem)
    cert = folder / ("host-" + nonce + ".pem")
    payload = dict(worker_id=data["worker_id"], certificate=str(cert), token_dpapi_path=str(credential),
                   connection=prefs, url=f"wss://127.0.0.1:{port}/work/v1/connect",
                   roots={}, scripts={}, windows={}, effects={"enabled": False})
    with cert.open("xb") as f:
        f.write(pem.encode("ascii"))
    try:
        with config.open("x", encoding="utf-8") as out:
            json.dump(payload, out, ensure_ascii=False, indent=2)
    except BaseException:
        cert.unlink()
        raise
