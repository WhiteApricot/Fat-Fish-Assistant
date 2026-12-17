"""Synthetic cold Windows transfer. Only a fresh fixture can be exported."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import tarfile

from fat_fish_management import instance
from fat_fish.communication.model import Account, ChatKind, Conversation, ProviderId
from fat_fish.core.identity import IdentityDirectory
from fat_fish.memory.runtime import MemoryRuntime, Scope, SourceEvent
from fat_fish.persona.chat_settings import ChatSettings
from test_memory_runtime import FaultBackend


async def exercise(root, write):
    private = root / "private"
    ids = IdentityDirectory(private / "ffa-identities-v2.sqlite3")
    actor = Account(ProviderId("qq", "synthetic"), "100001")
    qq = Conversation(actor.provider, "900", ChatKind.GROUP, "123456", "123456")
    lark = Conversation(ProviderId("lark", "offline"), "bot", ChatKind.GROUP, "oc_synthetic", "oc_synthetic")
    settings = ChatSettings(private / "ffa-chat-settings.json")
    prefs = {"cooldowns": {qq.storage_key: 350}, "global_features": {"naturalcommand": False}}
    persona = root / "persona/Persona_Master.md"
    if write:
        ids.confirm_owner_challenge(actor, ids.issue_owner_challenge(actor))
        ids.set_room(actor, qq, "smart")
        ids.set_room(actor, lark, "mention")
        ids.change_room_trust(actor, qq, trusted=True, expected=ids.trusted_room_status(actor, qq)[1:])
        settings.save(prefs)
        persona.write_text("合成角色 · 测试用", encoding="utf8")
    assert ids.owner_account() == actor
    assert ids.rooms_for_admin(actor, provider=lark.provider, bot=lark.bot) == [lark.peer]
    assert ids.trusted_rooms_for_owner(actor, bot=qq.bot) == [qq.peer]
    assert ids.rooms_for_admin(actor, provider=qq.provider, bot=qq.bot) == [qq.peer]
    assert settings.read() == prefs and persona.read_text("utf8") == "合成角色 · 测试用"
    db = private / "ffa-living-memory/governance.sqlite3"
    db.parent.mkdir(exist_ok=True)
    points = db.with_name("synthetic-index.json")
    backend = FaultBackend()
    if not write:
        backend.points = json.loads(points.read_bytes())
    runtime = MemoryRuntime(db, lambda: backend)
    await runtime.start()
    scope = Scope("test", "synthetic", "private", ids.principal_id(actor))
    try:
        if write:
            assert await runtime.submit(SourceEvent("test-source", scope, "合成测试松塔", scope.owner)) == "accepted"
        for _ in range(100):
            hits = await runtime.recall("松塔", (scope,))
            if hits:
                break
            await asyncio.sleep(.03)
        assert hits and "松塔" in str(hits)
        assert not await runtime.recall("松塔", (Scope("test", "synthetic", "private", "other"),))
    finally:
        await runtime.close()
    if write:
        points.write_text(json.dumps(backend.points), encoding="utf8")
    assert not json.loads((root / "data/cmd_config.json").read_bytes())["platform"]
    print("PASS synthetic identity, QQ and Lark rooms, QQ trust, chat policy, persona, SQLite memory and scope isolation", flush=True)


if __name__ == "__main__":
    if sys.flags.optimize:
        raise RuntimeError("Run without optimization")
    release = Path(sys.argv[1]).resolve(strict=True)
    archive = Path(sys.argv[2]).resolve()
    with tempfile.TemporaryDirectory(dir=archive.parent) as tmp:
        sample = Path(tmp) / "sample"
        snapshot = Path(tmp) / "snapshot"
        if os.name == "nt":
            instance.initialize(sample, release, seed_persona=False)
            # The fixture never exports the generated Windows credential or Dashboard tokens.
            (sample / "private/dashboard-credential.dpapi").unlink(missing_ok=True)
            config = sample / "data/cmd_config.json"
            data = json.loads(config.read_bytes())
            data["dashboard"] = {"host": "127.0.0.1", "port": 6185}
            config.write_text(json.dumps(data), encoding="utf8")
            asyncio.run(exercise(sample, True))
            instance.backup(sample, snapshot)
            with tarfile.open(archive, "x:gz") as package:
                package.add(snapshot, arcname="snapshot")
        else:
            with tarfile.open(archive, "r:gz") as package:
                package.extractall(tmp, filter="data")
            instance.restore(snapshot, sample, release)
            assert not (sample / "bin/ffmpeg.exe").exists() and os.access(sample / "bin/ffmpeg", os.X_OK)
            asyncio.run(exercise(sample, False))
            print("PASS native restore and Linux FFmpeg replacement")
