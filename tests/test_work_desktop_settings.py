import time
from types import SimpleNamespace as NS
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch

from fat_fish.external_platform.dsh_bili_settings import SettingsRequest
from fat_fish.gateway import desktop_work as work
from fat_fish.work import effects


def command(action, *args):
    return SettingsRequest.parse(dict(id="a"*32, section="chat", action=action,
                                      values=list(args), created_at=time.time())).command


class DesktopWorkSettingsTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))

    def test_effect_switches_share_state_and_require_owner(self):
        service = NS(store=NS(path=self.root / "work.sqlite3"), transport=NS(link=None))
        gateway = NS(path=self.root / "runtime", _work_service=service)
        with self.assertRaises(ValueError):
            command("effects-on", "unknown")
        with self.assertRaises(ValueError):
            command("work-start", "file")
        with self.assertRaises(PermissionError):
            work.apply(gateway, command("effects-off"), lambda: False)
        work.apply(gateway, command("effects-off"), lambda: True)
        self.assertTrue(effects.effect_settings(service)[""] == 0)
        effects.manage(service, ["popup", "off"])
        state = {s["name"]: s["enabled"] for s in work.snapshot(gateway)["effects"]}
        self.assertFalse(state["popup"])
        self.assertTrue(state["animation"])
        self.assertFalse(state[""])
        work.apply(gateway, command("effects-on", "popup"), lambda: True)
        self.assertTrue(effects.effect_settings(service)["popup"])

    @skipUnless(work.os.name == "nt", "Windows launcher")
    def test_start_is_idempotent_and_restart_requires_idle_worker(self):
        self.enterContext(patch.dict(work.os.environ, FFA_WORK_APP_HOME=str(self.root)))
        work.os.environ.pop("FFA_WORK_APP_PROGRAM", None)
        script, config, state = work.launcher(self.root)
        script.parent.mkdir()
        script.touch()
        config.touch()
        (self.root / "deepseek-key.txt").write_text("example")
        spawn = Mock()
        spawn.return_value.poll.return_value = None
        self.enterContext(patch.object(work.subprocess, "Popen", spawn))
        service = NS(store=NS(path=self.root / "work.sqlite3"), transport=NS(link=None))
        gateway = NS(path=self.root / "runtime", _work_service=service)
        for _ in range(2):
            work.apply(gateway, command("work-start"), lambda: True)
        spawn.assert_called_once()
        self.assertEqual(spawn.call_args.args[0][-4:], ["--config", str(config), "--state", str(state)])
        self.assertEqual(spawn.call_args.kwargs["env"]["FFA_WORK_DEEPSEEK_API_KEY"], "example")
        service.transport.link = object()
        self.assertEqual(work.snapshot(gateway)["status"], "设备已连接")
        service.transport.worker_id = "local"
        service.store.active_for = Mock(return_value=iter([[{}]]))
        self.assertFalse(work.snapshot(gateway)["canStop"])
        service.store.active_for.side_effect = lambda *a, **kw: iter([])

        def shutdown(argv, **kwargs):
            self.assertEqual(argv[-3:], ["--state", str(state), "--shutdown"])
            service.transport.link = None
            spawn.return_value.poll.return_value = 0

        self.enterContext(patch.object(work.subprocess, "run", shutdown))
        work.apply(gateway, command("work-restart"), lambda: True)
        self.assertEqual(spawn.call_count, 2)
        self.assertFalse(work.snapshot(gateway)["canStop"])

    @skipUnless(work.os.name == "nt", "Windows byte lock")
    def test_running_worker_detected_by_windows_lock(self):
        import msvcrt
        with (self.root / "worker.lock").open("w+b") as stream:
            stream.write(b"x")
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            self.assertTrue(work.local_running(NS(), self.root))
        self.assertFalse(work.local_running(NS(), self.root))
