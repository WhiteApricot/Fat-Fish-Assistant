from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from fat_fish_management.instance import seal_release
from fat_fish_management.manage import activate, convert_legacy_memory, recover_upgrade, retire_memory, startable_release
from fat_fish_management.memory_cutover import RETIREMENT, complete_memory_cutover


def sealed_release(path, vendor):
    (path / "plugins").mkdir(parents=True)
    (path / "release.json").write_text(json.dumps({"schema": 1, "vendor": vendor}), encoding="utf-8")
    gateway = path / "astrbot/astrbot/core/fat_fish_gateway.py"
    gateway.parent.mkdir(parents=True)
    gateway.write_text("from fat_fish.gateway.platform_gateway import PlatformGateway", encoding="utf-8")
    identity = path / "src/fat_fish/core/identity.py"
    identity.parent.mkdir(parents=True)
    identity.touch()
    if vendor:
        memory = path / "src/fat_fish/memory/living_memory_adapter.py"
        memory.parent.mkdir(parents=True)
        memory.touch()
    seal_release(path)
    return path


def populate(path, script):
    with closing(sqlite3.connect(path)) as db:
        db.executescript(script)


class MemoryCutoverTest(unittest.TestCase):
    def test_interrupted_cutover_remains_empty_and_recovers_forward(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            previous = sealed_release(base / "old", [])
            current = sealed_release(base / "new", [{"name": "astrbot_plugin_livingmemory"}])
            instance = base / "instance"
            private = instance / "private"
            legacy = private / "ffa-mem0"
            legacy.mkdir(parents=True)
            (instance / "data/plugins").mkdir(parents=True)
            (instance / "instance.json").write_text(json.dumps({"release": str(previous)}), encoding="utf-8")
            (private / "instance-identity.json").write_text('{"schema":2,"mode":"verified"}', encoding="utf-8")
            (private / "ffa-mem0.json").write_text('{"enabled":true,"content_cards":true}', encoding="utf-8")
            (private / "ffa-mem0.json.before-card-20261206").write_text("{}", encoding="utf-8")
            populate(private / "ffa-mem0-identities.sqlite3", """
                CREATE TABLE people(id TEXT);
                INSERT INTO people VALUES ('unchanged-principal');
            """)
            populate(legacy / "governance.sqlite3", """
                CREATE TABLE policy(scope TEXT, enabled INTEGER);
                INSERT INTO policy VALUES ('private-user', 0);
                CREATE TABLE scope_grant(scope TEXT,recipient TEXT,purpose TEXT,actor TEXT,tenant TEXT,bot TEXT);
                INSERT INTO scope_grant VALUES ('user-public','user','private_chat','user','local','bot');
                CREATE TABLE content_card(id TEXT);
                INSERT INTO content_card VALUES ('old-card');
            """)
            populate(private / "ffa-external-operations.db", """
                CREATE TABLE publication_experience(id TEXT);
                INSERT INTO publication_experience VALUES ('pending-old-memory');
            """)
            populate(private / "ffa-external-reads.db", """
                CREATE TABLE external_share_offer(evidence TEXT);
                INSERT INTO external_share_offer VALUES
                   ('{"memory_id":"old","card_id":"old-card","bot":"bot","delivery_text":"keep"}'),
                   ('{"fresh_video":true}');
            """)

            def fail_after_cutover(path, epoch):
                complete_memory_cutover(path, epoch)
                raise OSError("simulated interruption")

            with self.assertRaisesRegex(ValueError, "Convert the stopped instance"):
                activate(instance, current)
            with patch("fat_fish_management.manage.complete_memory_cutover", fail_after_cutover):
                with self.assertRaisesRegex(OSError, "simulated interruption"):
                    convert_legacy_memory(instance, current)
            with self.assertRaisesRegex(ValueError, "Interrupted upgrade"):
                startable_release(instance)

            recover_upgrade(instance)
            self.assertEqual(startable_release(instance), current)
            plugin_config = instance / "data/config/astrbot_plugin_livingmemory_config.json"
            config = json.loads(plugin_config.read_text(encoding="utf-8"))
            self.assertEqual(config["migration_settings"]["sqlite_journal_mode"], "wal")
            self.assertFalse(legacy.exists())
            self.assertFalse((private / "ffa-mem0.json.before-card-20261206").exists())
            with closing(sqlite3.connect(private / "ffa-identities-v2.sqlite3")) as db:
                self.assertEqual(db.execute("SELECT id FROM people").fetchall(), [("unchanged-principal",)])
            with closing(sqlite3.connect(private / "ffa-living-memory/governance.sqlite3")) as db:
                self.assertEqual(db.execute("SELECT scope,enabled FROM policy").fetchall(), [("private-user", 0)])
                self.assertEqual(db.execute("SELECT count(*) FROM scope_grant").fetchone(), (1,))
                self.assertEqual(db.execute("SELECT count(*) FROM content_card").fetchone(), (0,))
            with closing(sqlite3.connect(private / "ffa-external-operations.db")) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM publication_experience").fetchone(), (0,))
            with closing(sqlite3.connect(private / "ffa-external-reads.db")) as db:
                offers = [json.loads(row[0]) for row in db.execute("SELECT evidence FROM external_share_offer")]
                self.assertEqual(offers, [{"bot": "bot", "delivery_text": "keep", "retired_card": True},
                                          {"fresh_video": True}])
            with self.assertRaisesRegex(ValueError, "retired memory"):
                activate(instance, previous)
            retire_memory(instance)
            self.assertFalse((instance / RETIREMENT).exists())
