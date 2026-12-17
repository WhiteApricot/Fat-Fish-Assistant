"""Inert wheel fixtures. No compiled code is imported or executed."""
import base64
import hashlib
from importlib.machinery import EXTENSION_SUFFIXES
from pathlib import Path
import tempfile
import unittest
from zipfile import ZipFile

from packaging.tags import sys_tags

from fat_fish_management.plugin_compatibility import inspect_package
from fat_fish_management.plugin_inventory import fingerprint
from fat_fish_management.plugin_normalize import normalized_package
from fat_fish_management.plugin_wheels import DIRECTORY, resolve, stage


class NativeWheels(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.plugin = self.root / "plugin"
        self.plugin.mkdir()
        (self.plugin / "metadata.yaml").write_text("name: probe\nversion: 1")
        (self.plugin / "main.py").write_text("raise AssertionError")
        (self.plugin / "requirements.txt").write_text("ffa-native-probe")
        self.tag = str(next(sys_tags()))
        self.module = "_ffa_probe" + EXTENSION_SUFFIXES[0]

    def wheel(self, *, filename_tag=None, header_tag=None, module=None, corrupt=False, additional=None):
        name = "ffa_native_probe-1.0"
        path = self.root / f"{name}-{filename_tag or self.tag}.whl"
        prefix = name + ".dist-info/"
        entries = {
            prefix + "METADATA": b"Name: ffa-native-probe\nVersion: 1.0\n",
            prefix + "WHEEL": f"Wheel-Version: 1.0\nTag: {header_tag or self.tag}\n".encode(),
            module or self.module: b"NOT AN EXECUTABLE",
        }
        entries.update(additional or {})
        with ZipFile(path, "w") as z:
            rows = []
            for key, data in entries.items():
                digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
                rows.append(f"{key},sha256={digest},{len(data)}")
                z.writestr(key, data + b"!" if corrupt and key == (self.module if corrupt is True else corrupt) else data)
            rows.append(prefix + "RECORD,,")
            z.writestr(prefix + "RECORD", "\n".join(rows))
        return path

    def test_platform_and_record_are_verified_before_capability_review(self):
        path = self.wheel()
        row = inspect_package(self.plugin, wheelhouse=self.root)
        self.assertEqual(row["wheels"]["ffa-native-probe"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(row["modules"], ["_ffa_probe"])
        self.assertIn("native_dependency", {item["capability"] for item in row["review"]})
        self.assertEqual(fingerprint(self.plugin), row["files"])
        (self.plugin / DIRECTORY / self.module).write_bytes(b"tamper")
        self.assertNotEqual(fingerprint(self.plugin), row["files"])
        with self.assertRaises(ValueError), normalized_package(self.plugin):
            self.fail("a plugin cannot supply the reserved dependency directory")

    def test_wheel_metadata_is_checked_without_claiming_a_module(self):
        notes = {".DS_Store": b"desktop metadata", "README.md": b"notes", "LICENSE": b"terms"}
        path = self.wheel(additional=notes)
        _, modules = stage(self.plugin, {"ffa-native-probe": path}, ())
        self.assertEqual(modules, ["_ffa_probe"])
        for name, payload in notes.items():
            self.assertEqual((self.plugin / DIRECTORY / name).read_bytes(), payload)
        path = self.wheel(additional=notes, corrupt=".DS_Store")
        with self.assertRaisesRegex(ValueError, "RECORD"):
            stage(self.root / "tampered", {"ffa-native-probe": path}, ())

    def test_metadata_exception_does_not_hide_imports(self):
        for i, name in enumerate((".DS_Store/sub.py", "README.md/package.py", "sys.py", "README.pth")):
            with self.subTest(name=name):
                path = self.wheel(additional={name: b"pass"})
                with self.assertRaises(ValueError):
                    stage(self.root / str(i), {"ffa-native-probe": path}, ())

    def test_foreign_tag_is_not_a_candidate(self):
        self.wheel(filename_tag="cp39-cp39-other_os")
        with self.assertRaisesRegex(ValueError, "兼容"):
            resolve(["ffa-native-probe"], self.root)

    def test_verified_dependency_capabilities_retain_path_and_line(self):
        self.wheel(additional={"ffa_probe/helper.py": b"import sys\nsys.modules.copy()\neval('1')\n",
                               "ffa_native_probe-1.0.data/scripts/helper.py": b"raise AssertionError",
                               "ffa_native_probe-1.0.data/data/share/man/man1/helper.1": b"doc"})
        row = inspect_package(self.plugin, wheelhouse=self.root)
        self.assertIn({"file": DIRECTORY + "/ffa_probe/helper.py", "line": 3,
                       "capability": "dependency_eval"}, row["review"])
        self.assertFalse((self.root / "scripts").exists())

    def test_registry_mutation_in_verified_dependency_is_still_blocked(self):
        self.wheel(additional={"ffa_probe/helper.py": b"import sys\nsys.modules['example'] = 1"})
        with self.assertRaisesRegex(ValueError, "写入宿主注册表"):
            inspect_package(self.plugin, wheelhouse=self.root)

    def test_dependency_lazy_imports_and_shared_registry_are_distinct(self):
        self.wheel(additional={"ffa_probe/helper.py": b"""import sys
sys.modules[__name__].__class__ = Lazy
sys.modules[__name__] = Lazy(__name__)
sys.modules[key] = module
sys.modules.pop(key, None)
@cli.command("install")
def install(): pass
"""})
        row = inspect_package(self.plugin, wheelhouse=self.root, market_review=True)
        self.assertNotIn("install", row["commands"])
        self.assertEqual(sorted(item["line"] for item in row["review"]
                                if item["capability"] == "registry_change"), [4, 5])

    def test_no_native_payload_in_pure_wheel_or_mismatching_record(self):
        for i, options in enumerate([
            {"filename_tag": "py3-none-any"}, {"header_tag": "py3-none-any"}, {"corrupt": True},
            {"module": "re" + EXTENSION_SUFFIXES[0]}, {"module": "packaging/native.py"},
            {"module": "probe/load.exe"}, {"module": "probe/load.PTH"}, {"module": "../outside.py"},
        ]):
            with self.subTest(options=options):
                path = self.wheel(**options)
                with self.assertRaises(ValueError):
                    stage(self.root / str(i), {"ffa-native-probe": path}, ())

    def test_portable_wrapper_can_narrow_platform_only(self):
        from packaging.tags import platform_tags
        tag = "py3-none-" + next(platform_tags())
        path = self.wheel(filename_tag=tag, header_tag="py3-none-any", module="probe/helper.py")
        stage(self.plugin, {"ffa-native-probe": path}, ())
        for header, module in [("py3-none-any", self.module), ("py2-none-any", "probe/helper.py"),
                               ("py3-none-any", "probe/bad.exe")]:
            with self.subTest(header=header, module=module):
                path = self.wheel(filename_tag=tag, header_tag=header, module=module)
                with self.assertRaises(ValueError):
                    stage(self.root / "bad", {"ffa-native-probe": path}, ())

    def test_bundled_helper_machine(self):
        from fat_fish_management.plugin_wheels import _check_helper
        payload = b"MZ" + bytes(58) + (64).to_bytes(4, "little") + b"PE\0\0\x64\x86"
        _check_helper(payload, "win_amd64")
        for platform in ["win_arm64", "win32", "unknown"]:
            with self.assertRaises(ValueError):
                _check_helper(payload, platform)
