"""Exercise real CMD and Windows PowerShell with a local controller double."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


@unittest.skipUnless(os.name == "nt", "Windows desktop entry points")
class WindowsShortcuts(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        project = Path(__file__).resolve().parents[1]
        self.repo = self.folder / "app with spaces"
        for name in ["scripts/desktop", "Windows"]:
            shutil.copytree(project / name, self.repo / name)
        self.root = self.folder / "installed copy"
        self.root.mkdir()
        for name in ["src", "plugins"]:
            (self.repo / name).mkdir()
        (self.root / "instance").mkdir()
        (self.root / "instance/instance.json").write_text("{}")
        (self.root / ".ffa-managed.json").write_text("{}")
        (self.root / "installation.json").write_text(json.dumps(
            {"chat_python": sys.executable, "instance": "instance"}))
        (self.repo / "ffa.py").write_text("""
import json, sys
from pathlib import Path
root = Path(sys.argv[2])
with (root / 'actions').open('a') as stream:
    print(' '.join(sys.argv[3:]), file=stream)
if (root / 'reject').exists():
    print(json.dumps(dict(ok=False, errors=[dict(message='failed',hint='fixture')])))
    sys.exit(1)
print(json.dumps(dict(ok=True, data=dict(dashboard=dict(port=1234),dashboard_password_file='file'))))
""")
        registry = self.folder / "Fat-Fish-Assistant-launcher/installation.txt"
        registry.parent.mkdir()
        registry.write_text(str(self.root), encoding="utf8")

    def invoke(self, action, ok=True, extra=""):
        name = self.repo / f"Windows/{action}-Fat-Fish-Assistant.cmd"
        result = subprocess.run(
            ["cmd.exe", "/d", "/c", "call", str(name), "-NoBrowser", *extra.split()],
            cwd=self.folder, env=dict(os.environ, LOCALAPPDATA=str(self.folder)),
            input=b"\n", capture_output=True, timeout=30,
        )
        self.assertEqual(result.returncode == 0, ok, (result.stdout, result.stderr))

    def test_one_click_actions_and_failures(self):
        self.invoke("Start")
        self.invoke("Stop")
        self.invoke("Stop")
        (self.root / "reject").touch()
        self.invoke("Stop", ok=False)
        self.invoke("Start", ok=False, extra="-Root unknown")
        self.assertEqual((self.root / "actions").read_text().splitlines(),
                         ["daily-start", "config show", "stop", "stop", "stop"])

    def test_bound_panel_does_not_fall_back_to_registered_installation(self):
        channel = self.root / "instance/private/ffa-dsh-bili-settings"
        channel.mkdir(parents=True)
        panel = channel.parent / "panel.json"
        panel.write_text(json.dumps({"directory": str(channel), "python": sys.executable,
                                     "snowlumaPort": 5231}))
        binding = self.repo / "Windows/instance.txt"
        binding.write_text(str(panel), encoding="utf8")
        controller = self.repo / "fat_fish_management/desktop_controls.py"
        controller.parent.mkdir()
        controller.write_text("""
import sys
from pathlib import Path
assert sys.argv[2] == '--instance'
with (Path(sys.argv[3]) / 'calls').open('a') as stream:
    print(sys.argv[1], *sys.argv[4:], file=stream)
""")
        self.invoke("Start")
        self.invoke("Stop")
        binding.write_text("missing", encoding="utf8")
        self.invoke("Start", ok=False)
        self.assertFalse((self.root / "actions").exists())
        self.assertEqual((self.root / "instance/calls").read_text().splitlines(),
                         ["start --snowluma-port 5231", "stop"])
