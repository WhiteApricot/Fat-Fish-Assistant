import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from fat_fish.work import effects


class AnimationSwitchTest(unittest.TestCase):
    def test_migration_and_aliases(self):
        with TemporaryDirectory() as folder:
            service = SimpleNamespace(store=SimpleNamespace(path=Path(folder) / "tasks.sqlite3"))
            db = sqlite3.connect(Path(folder) / "effects.sqlite3")
            with db:
                db.execute("CREATE TABLE switches (name TEXT PRIMARY KEY, enabled INTEGER NOT NULL)")
                db.executemany("INSERT INTO switches VALUES (?, ?)", [("hearts", 1), ("fireworks", 0), ("popup", 1)])
            db.close()
            self.assertEqual({"animation": 0, "popup": 1}, effects.effect_settings(service))
            for name in effects.ANIMATIONS:
                with self.assertRaises(effects.EffectDisabledError):
                    effects.check_enabled(service, name)
            effects.manage(service, ["hearts", "on"])
            effects.check_enabled(service, "fireworks")
            effects.manage(service, ["animation", "off"])
            self.assertIn("动画（animation）已关闭", effects.manage(service, ["fireworks", "status"]))
            effects.check_enabled(service, "popup")
