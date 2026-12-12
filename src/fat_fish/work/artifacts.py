"""bounded local staging for Worker artifacts."""
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re

from .protocol import ARTIFACT_LIMIT, block, uuid_text

ARTIFACT_RETENTION_SECONDS = 48 * 3600


@dataclass
class Download:
    task_id: str
    artifact_id: str
    filename: str
    size: int
    sha256: str
    content_type: str
    partial: Path
    target: Path
    offset: int = 0

    @property
    def detail(self):
        return {"artifact_id": self.artifact_id, "filename": self.filename,
                "size": self.size, "sha256": self.sha256, "content_type": self.content_type,
                "path": str(self.target)}


class ArtifactReceiver:
    def __init__(self, path, store):
        self.path = path
        self.store = store
        self.transfers = {}
        self.path.mkdir(parents=True, exist_ok=True)

    def offer(self, offer):
        ident = uuid_text(offer.get("transfer_id"))
        artifact_id = uuid_text(offer.get("artifact_id"))
        task_id = uuid_text(offer.get("task_id"))
        task = self.store.get(task_id)
        if not task or task["state"] in {"cancelled", "expired", "rejected"}:
            raise ValueError("Task is not entitled to deliver an artifact")
        name, size = offer.get("filename"), offer.get("size")
        digest, kind = offer.get("sha256"), offer.get("content_type")
        if (not isinstance(name, str) or not 0 < len(name) <= 180
                or name in {".", ".."} or any(x in name for x in "\\/:\0\r\n")
                or type(size) is not int or not 0 <= size <= ARTIFACT_LIMIT
                or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
                or not isinstance(kind, str) or not re.fullmatch(r"[A-Za-z0-9.+-]+/[A-Za-z0-9.+-]+", kind)):
            raise ValueError("Invalid artifact offer")
        if task["role"] == "global_admin" and (task["action"] != "screen.capture"
                or size > 8 * 1024 * 1024 or kind not in {"image/png", "image/jpeg"}):
            raise ValueError("Invalid shared display artifact")
        staged = self.path / f"{task_id}.{artifact_id}.part"
        target = self.path / f"{task_id}.{artifact_id}.bin"
        expected = Download(task_id, artifact_id, name, size, digest, kind, staged, target)
        previous = self.store.artifact(task_id, artifact_id, include_expired=True)
        if previous:
            if previous.get("expired"):
                raise ValueError("Artifact retention elapsed")
            if previous != expected.detail:
                raise ValueError("Changed committed artifact")
            expected.offset = size
            return expected, "ready"
        if any(x.task_id == task_id and x.artifact_id == artifact_id and key != ident
               for key, x in self.transfers.items()):
            raise ValueError("Artifact already offered")
        if ident in self.transfers and self.transfers[ident].detail != expected.detail:
            raise ValueError("Changed artifact transfer")
        reservation = sum(x.stat().st_size for x in self.path.glob("*.bin"))
        reservation += sum(x.size for key, x in self.transfers.items() if key != ident)
        if (len(self.transfers) >= 2 and ident not in self.transfers
                or reservation + size > 1024 ** 3):
            raise ValueError("Artifact staging capacity exceeded")
        if staged.exists():
            # Only synchronized bytes are acknowledged. Their final hash is verified on commit.
            expected.offset = staged.stat().st_size
            if expected.offset > size:
                raise ValueError("Artifact resume offset exceeds size")
        else:
            staged.touch(exist_ok=False)
        self.transfers[ident] = expected
        return expected, "receiving"

    def append(self, data):
        ident, offset, payload = block(data)
        item = self.transfers.get(ident)
        if not item or offset + len(payload) > item.size:
            raise ValueError("Invalid binary transfer")
        if offset < item.offset:
            with item.partial.open("rb") as file:
                file.seek(offset)
                if offset + len(payload) > item.offset or file.read(len(payload)) != payload:
                    raise ValueError("Changed duplicate data")
        elif offset == item.offset:
            with item.partial.open("r+b") as file:
                file.seek(offset)
                file.write(payload)
                file.flush()
                os.fsync(file.fileno())
            item.offset += len(payload)
        return ident, item

    def commit(self, request):
        ident = uuid_text(request.get("transfer_id"))
        item = self.transfers.get(ident)
        if (not item or item.offset != item.size
                or item.task_id != request.get("task_id") or item.artifact_id != request.get("artifact_id")):
            raise ValueError("Artifact not ready")
        with item.partial.open("rb") as file:
            valid = hashlib.file_digest(file, "sha256").hexdigest() == item.sha256
        if not valid:
            item.partial.unlink(missing_ok=True)
            self.transfers.pop(ident, None)
            raise ValueError("Artifact checksum mismatch")
        item.partial.replace(item.target)
        self.store.put_artifact(item.task_id, item.artifact_id, item.detail)
        self.transfers.pop(ident)
        return item


def prune_completed(store, downloads, uploads, cutoff, *, items=None):
    """Discard only managed payloads, retaining the ledger and its tombstone."""
    expired = 0
    for task_id, artifact_id, item in (store.artifacts_due(cutoff) if items is None else items):
        try:
            uuid_text(task_id)
            uuid_text(artifact_id)
            path = Path(item["path"])
        except (KeyError, TypeError, ValueError):
            continue
        if path not in {downloads / f"{task_id}.{artifact_id}.bin", uploads / artifact_id}:
            continue
        try:
            path.unlink(missing_ok=True)
        except OSError:
            # For example Windows may still be holding a file during upload.
            continue
        store.mark_artifact_expired(task_id, artifact_id)
        expired += 1
    return expired
