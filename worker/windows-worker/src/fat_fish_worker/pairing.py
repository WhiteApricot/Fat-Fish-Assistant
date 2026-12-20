"""Import a short-lived Work invitation sealed to the current Windows user."""
from base64 import b64decode
import ctypes
from ctypes import wintypes as w
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import ssl
from urllib.parse import urlsplit
from uuid import UUID, uuid4


def unprotect(encrypted):
    return _dpapi(encrypted, True)


def protect(raw):
    return _dpapi(raw, False)


def _dpapi(encrypted, decrypt):
    if os.name != "nt":
        raise ValueError("DPAPI device credentials require Windows")

    class Blob(ctypes.Structure):
        _fields_ = [("size", w.DWORD), ("data", ctypes.c_void_p)]

    raw = ctypes.create_string_buffer(encrypted)
    result = Blob()
    api = ctypes.WinDLL("crypt32", use_last_error=True)
    function = api.CryptUnprotectData if decrypt else api.CryptProtectData
    function.argtypes = (ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
                                      ctypes.c_void_p, ctypes.c_void_p, w.DWORD, ctypes.POINTER(Blob))
    src = Blob(len(encrypted), ctypes.cast(raw, ctypes.c_void_p))
    if not function(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(result)):
        raise ctypes.WinError(ctypes.get_last_error())
    kernel = ctypes.WinDLL("kernel32")
    kernel.LocalFree.argtypes, kernel.LocalFree.restype = (ctypes.c_void_p,), ctypes.c_void_p
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        kernel.LocalFree(result.data)


def _exclusive(path, data, created):
    with path.open("xb") as stream:
        created.append(path)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def redeem(invitation, config, *, decrypt=unprotect):
    if invitation.is_symlink() or config.is_symlink():
        raise ValueError("配对文件须使用本机的实际路径")
    invitation = invitation.resolve(strict=True)
    target = config.resolve()
    if target == invitation:
        raise ValueError("邀请文件和 Worker 配置须使用不同路径")
    with invitation.open("rb") as stream:
        envelope = stream.read(65537)
    if not 0 < len(envelope) <= 65536:
        raise ValueError("无效的配对文件")
    try:
        payload = json.loads(decrypt(envelope))
        key = str(UUID(payload["invitation_id"]))
        expiry = datetime.fromisoformat(payload["expires_at"])
        now = datetime.now(timezone.utc)
        port = urlsplit(payload["url"]).port
        expected = f"wss://127.0.0.1:{port}/work/v1/connect"
        valid = (type(payload["version"]) is int and payload["version"] == 1
                 and Path(payload["location"]) == invitation and 0 < (expiry - now).total_seconds() <= 600
                 and type(payload["generation"]) is int and payload["generation"] > 0
                 and isinstance(payload["worker_id"], str) and re.fullmatch(r"[A-Za-z0-9._-]{1,80}", payload["worker_id"])
                 and port is not None and 1024 <= port <= 65535 and payload["url"] == expected)
        if not valid:
            raise ValueError
        cert = payload["certificate"]
        ssl.create_default_context(cadata=cert)
        credential = b64decode(payload["credential"], validate=True)
        if not re.fullmatch(rb"[A-Za-z0-9_-]{43}", decrypt(credential)):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError("邀请已过期、路径有变动或格式不正确") from exc

    target.parent.mkdir(parents=True, exist_ok=True)
    previous = json.loads(target.read_text(encoding="utf-8-sig")) if target.exists() else None
    if previous is not None:
        if (not isinstance(previous, dict) or previous.get("worker_id") != payload["worker_id"]
                or previous.get("url") != expected or type(previous.get("pairing_generation", 0)) is not int
                or previous.get("pairing_generation", 0) >= payload["generation"]):
            raise ValueError("邀请与已有配对不一致，或凭据代次已经使用")
    cert_path = target.parent / f"ffa-certificate-{key}.pem"
    token_path = target.parent / f"pairing-{key}.dpapi"
    draft = target.parent / f".worker-pairing-{key}.tmp"
    settings = dict(previous or {"roots": {}, "scripts": {}, "windows": {}, "effects": {"enabled": False}})
    settings.update(worker_id=payload["worker_id"], url=expected, certificate=str(cert_path),
                    token_dpapi_path=str(token_path), pairing_generation=payload["generation"])
    settings.pop("token", None)
    settings.pop("test_mode", None)
    # A protected invitation is bound to the issuer's path and can only be claimed once there.
    claim = invitation.with_name(f".work-invitation-{key}.used")
    lock = target.parent / f".{target.name}.pairing.lock"
    if target in {claim, cert_path, token_path, draft, lock}:
        raise ValueError("Worker 配置须使用独立文件名")
    with lock.open("a+b") as stream:
        _install(stream, invitation, target, previous, settings, cert, credential, claim,
                 cert_path, token_path, draft)


def _install(lock, invitation, target, previous, settings, cert, credential, claim, cert_path, token_path, draft):
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    current = json.loads(target.read_text(encoding="utf-8-sig")) if target.is_file() else None
    if previous != current:
        raise ValueError("Worker 配置已被其他进程修改，请重试")
    created = []
    try:
        _exclusive(claim, b"paired\n", created)
        _exclusive(cert_path, cert.encode("ascii"), created)
        _exclusive(token_path, credential, created)
        _exclusive(draft, json.dumps(settings, ensure_ascii=False, indent=2).encode("utf-8"), created)
        draft.replace(target)
    except OSError:
        for path in reversed(created):
            path.unlink(missing_ok=True)
        raise
    try:
        invitation.unlink()
    except OSError:
        pass
