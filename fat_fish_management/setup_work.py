"""Provision a same-user Windows Work pair for an isolated or stopped FFA instance."""
import argparse
from base64 import b64encode
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from ipaddress import ip_address
import json
import os
from pathlib import Path
import re
import secrets
import sys
from uuid import uuid4

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from fat_fish.core.local_credentials import _crypt


def loopback_certificate():
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "FFA Work loopback")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
        .sign(key, hashes.SHA256())
    )
    return (
        cert.public_bytes(serialization.Encoding.PEM),
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                          serialization.NoEncryption()),
    )


def _json(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _new_file(path, body, created):
    with path.open("xb") as target:
        created.append(path)
        target.write(body)
        target.flush()
        os.fsync(target.fileno())


@contextmanager
def _pairing_lock(directory):
    with (directory / "pairing.lock").open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def issue_invitation(instance, destination, worker_id, port, *, rotate=False, protect=_crypt):
    private = instance.resolve() / "private"
    if not private.is_dir():
        raise ValueError("肥鱼助手实例的私有目录不存在")
    invitation = destination.resolve()
    if not invitation.parent.is_dir() or destination.is_symlink() or invitation.exists():
        raise ValueError("Use a new invitation filename in an existing directory")
    state = private / "work"
    config = private / "ffa-work.json"
    if invitation == config or invitation.is_relative_to(state):
        raise ValueError("Use a separate path for the invitation")
    cert, key, revoked = (state / filename for filename in ("certificate.pem", "private-key.pem", "revoked"))
    state.mkdir(mode=0o700, exist_ok=True)

    with _pairing_lock(state):
        previous = json.loads(config.read_text(encoding="utf-8")) if config.is_file() else None
        if rotate != bool(previous):
            raise ValueError("Use rotation for an existing pair, or initial pairing for a new instance")
        if revoked.exists() and not rotate:
            raise ValueError("Use rotation to recover a revoked pair")
        if previous:
            worker_id = previous["worker_id"]
            port = previous["port"]
            certificate = cert.read_bytes()
        else:
            certificate, private_key = loopback_certificate()
        if (not isinstance(worker_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", worker_id)
                or type(port) is not int or not 1024 <= port <= 65535):
            raise ValueError("Invalid Worker ID or listen port")
        generation = (previous.get("pairing_generation", 0) if previous else 0) + 1
        token = secrets.token_urlsafe(32).encode("ascii")
        invitation_id = str(uuid4())
        expires = datetime.now(timezone.utc) + timedelta(minutes=10)
        payload = {
            "version": 1, "invitation_id": invitation_id, "location": str(invitation),
            "expires_at": expires.isoformat(), "generation": generation,
            "worker_id": worker_id, "url": f"wss://127.0.0.1:{port}/work/v1/connect",
            "certificate": certificate.decode("ascii"), "credential": b64encode(protect(token)).decode("ascii"),
        }
        settings = dict(previous or {}, enabled=True, worker_id=worker_id, port=port,
                        pairing_generation=generation, token_sha256=sha256(token).hexdigest())
        temporary = private / f".ffa-work-{invitation_id}.tmp"
        entries = ([] if previous else [(cert, certificate), (key, private_key)]) + [
            (invitation, protect(_json(payload))), (temporary, _json(settings)),
        ]
        created = []
        try:
            for path, body in entries:
                _new_file(path, body, created)
            temporary.replace(config)
        except OSError:
            for path in reversed(created):
                path.unlink(missing_ok=True)
            raise
        revoked.unlink(missing_ok=True)
    return invitation


def provision(instance, worker, worker_id, port, *, protect=_crypt):
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", worker_id) or not 1024 <= port <= 65535:
        raise ValueError("Invalid Worker ID or listen port")
    instance, worker = instance.resolve(), worker.resolve()
    if instance == worker or worker.is_relative_to(instance) or instance.is_relative_to(worker):
        raise ValueError("请为肥鱼助手与 Worker 使用不同的目录")
    private = instance / "private"
    host_work = private / "work"
    if not private.is_dir():
        raise ValueError("肥鱼助手实例的私有目录不存在")
    cert, key = loopback_certificate()
    token = secrets.token_urlsafe(32).encode("ascii")
    encrypted = protect(token)
    server_config = private / "ffa-work.json"
    worker_config = worker / "config.json"
    worker_cert = worker / "ffa-certificate.pem"
    worker_token = worker / "pairing.dpapi"
    outputs = [
        (host_work / "certificate.pem", cert),
        (host_work / "private-key.pem", key),
        (worker_cert, cert),
        (worker_token, encrypted),
        (worker_config, _json({
            "worker_id": worker_id, "certificate": str(worker_cert),
            "url": f"wss://127.0.0.1:{port}/work/v1/connect",
            "token_dpapi_path": str(worker_token),
            "roots": {}, "scripts": {}, "windows": {}, "effects": {"enabled": False},
        })),
        (server_config, _json({
            "enabled": True, "port": port, "worker_id": worker_id,
            "token_sha256": sha256(token).hexdigest(),
        })),
    ]
    if any(path.exists() or path.is_symlink() for path, _ in outputs):
        raise FileExistsError("Existing Work configuration or credential is present")
    created = []
    try:
        for path, body in outputs:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with path.open("xb") as target:
                created.append(path)
                target.write(body)
                target.flush()
                os.fsync(target.fileno())
    except OSError:
        for path in reversed(created):
            path.unlink(missing_ok=True)
        raise
    return worker_config


def accept_device(instance, request, worker_id, port, *, rotate=False):
    """Install a device verifier. Only a public certificate returns to Windows."""
    import time
    from uuid import UUID

    private = instance.resolve() / "private"
    if (not private.is_dir() or type(port) is not int or not 1024 <= port <= 65535
            or not re.fullmatch(r"[0-9A-Za-z._-]{1,80}", worker_id)
            or not isinstance(request, dict) or set(request) != {"request_id", "version", "expires", "token_sha256"}
            or request["version"] != 1 or str(UUID(request["request_id"])) != request["request_id"]
            or type(request["expires"]) is not int or not 0 < request["expires"] - time.time() <= 600
            or not re.fullmatch("[0-9a-f]{64}", request["token_sha256"])):
        raise ValueError("Invalid or expired device request")
    folder = private / "work"
    folder.mkdir(mode=0o700, exist_ok=True)
    config = private / "ffa-work.json"
    with _pairing_lock(folder):
        if config.exists() != rotate:
            raise ValueError("Use explicit replacement only for a previously paired device")
        previous = json.loads(config.read_bytes()) if rotate else {}
        if rotate:
            port, worker_id = previous["port"], previous["worker_id"]
        cert, key = folder / "certificate.pem", folder / "private-key.pem"
        if rotate:
            public = cert.read_bytes()
            if not key.is_file() or previous.get("token_sha256") == request["token_sha256"]:
                raise ValueError("Expected fresh device credentials and existing TLS key")
        else:
            public, secret = loopback_certificate()
        settings = dict(previous, enabled=True, port=port, worker_id=worker_id,
                        pairing_generation=previous.get("pairing_generation", 0) + 1,
                        token_sha256=request["token_sha256"])
        created = []
        try:
            if not rotate:
                _new_file(cert, public, created)
                _new_file(key, secret, created)
                key.chmod(0o600)
            temp = private / (".work-" + str(uuid4()) + ".tmp")
            _new_file(temp, _json(settings), created)
            temp.chmod(0o600)
            temp.replace(config)
        except OSError:
            for file in reversed(created):
                file.unlink(missing_ok=True)
            raise
        (folder / "revoked").unlink(missing_ok=True)
    return dict(request, worker_id=worker_id, port=port, certificate=public.decode("ascii"))


def main():
    parser = argparse.ArgumentParser(description="Prepare a local Work pair for the current Windows user")
    parser.add_argument("--instance", type=Path, required=True)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--worker", type=Path, help="Provision a new Worker directory")
    action.add_argument("--invite", type=Path, help="Issue a same-user, ten-minute pairing invitation")
    action.add_argument("--rotate", type=Path, help="Replace the current credential and issue a fresh invitation")
    action.add_argument("--accept-device", action="store_true", help="Accept a device request from stdin")
    action.add_argument("--replace-device", action="store_true", help="Replace a previous pair from stdin")
    action.add_argument("--status", action="store_true", help="Inspect the configured pairing")
    action.add_argument("--revoke", action="store_true", help="Revoke the pairing and stop active task grants")
    parser.add_argument("--worker-id", default="windows-work")
    parser.add_argument("--port", type=int, default=18741)
    args = parser.parse_args()
    if args.accept_device or args.replace_device:
        try:
            data = json.loads(sys.stdin.buffer.read(4097).decode("utf-8-sig"))
            result = accept_device(args.instance, data, args.worker_id, args.port, rotate=args.replace_device)
        except (ValueError, KeyError, AttributeError, TypeError, OSError):
            parser.exit(1, "Device request failed. Check request expiry, registration and instance.\n")
        print(json.dumps(result))
        return
    if os.name != "nt" and not (args.status or args.revoke):
        parser.exit(2, "Local Work pairing requires Windows.\n")
    try:
        if args.status or args.revoke:
            private = args.instance.resolve() / "private"
            config = private / "ffa-work.json"
            marker = private / "work" / "revoked"
            if not config.is_file():
                if args.status:
                    print("Work pair is not configured")
                    return
                raise ValueError("Work pair is not configured")
            if args.revoke:
                with _pairing_lock(marker.parent):
                    try:
                        marker.touch(mode=0o600, exist_ok=False)
                    except FileExistsError:
                        pass
            settings = json.loads(config.read_text(encoding="utf-8"))
            status = "revoked" if marker.exists() else "configured" if settings.get("enabled") is True else "disabled"
            print(f"Work pair {settings['worker_id']}: {status}")
            return
        invitation = args.invite or args.rotate
        if invitation:
            path = issue_invitation(args.instance, invitation, args.worker_id, args.port, rotate=bool(args.rotate))
            print(f"Work invitation created at {path}")
            return
        path = provision(args.instance, args.worker, args.worker_id, args.port)
    except (OSError, ValueError, RuntimeError, KeyError, AttributeError) as exc:
        parser.exit(1, f"Work setup failed: {exc}\n")
    print(f"Worker configuration created at {path}")


if __name__ == "__main__":
    main()
