"""No sockets, subprocesses or plugin imports are needed for acquisition tests."""
import subprocess
import io
from types import SimpleNamespace
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from fat_fish_management.plugin_compatibility import dependencies
from fat_fish_management.plugin_wheels import resolve, stage


class DownloadTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.cache = self.root / "cache"
        self.requirements = self.root / "requirements.txt"
        self.requirements.write_text("ffa-demo[feature]>=1\n", encoding="utf8")
        self.files = {}
        for name in ("ffa-demo", "ffa-child"):
            module = name.replace("-", "_")
            wheel = f"{module}-1.1-py3-none-any.whl"

            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                z.writestr(module + "/__init__.py", "raise AssertionError('no import')")
                extra = ('Provides-Extra: feature\nRequires-Dist: ffa-child; extra == "feature"\n'
                         if name == "ffa-demo" else "")
                z.writestr(module + "-1.1.dist-info/METADATA", f"Name: {name}\nVersion: 1.1\n{extra}")
            self.files[name] = (wheel, buf.getvalue())
        env = patch.dict(os.environ, {"PIP_NO_INDEX": "0"})
        env.start()
        self.addCleanup(env.stop)
        reader = patch("fat_fish_management.plugin_download.subprocess", wraps=subprocess,
                       TimeoutExpired=subprocess.TimeoutExpired, DEVNULL=subprocess.DEVNULL,
                       PIPE=subprocess.PIPE, CREATE_NO_WINDOW=0)
        self.fetch = reader.start().run
        self.fetch.side_effect = self.download
        self.addCleanup(reader.stop)

    def download(self, argv, **options):
        self.assertIn("download", argv)
        self.assertNotIn("install", argv)
        for arg in ["--only-binary=:all:", "--no-deps", "--isolated", "-I"]:
            self.assertIn(arg, argv)
        self.assertEqual(options["cwd"], argv[argv.index("--dest")+1])
        key = argv[-1].split(">")[0]
        filename, data = self.files[key]
        (Path(options["cwd"]) / filename).write_bytes(data)
        return SimpleNamespace(returncode=0)

    def test_download_and_replay_without_network(self):
        lock, wheels = dependencies(self.requirements, self.cache, download=True)
        self.assertEqual(lock, {"ffa-demo": "1.1", "ffa-child": "1.1"})
        self.assertEqual(self.fetch.call_count, 2)
        self.assertEqual(dependencies(self.requirements, self.cache), (lock, wheels))
        self.assertEqual(dependencies(self.requirements, self.cache, download=True), (lock, wheels))
        self.assertEqual(self.fetch.call_count, 2)
        hashes, modules = stage(self.root, wheels, ())
        self.assertEqual(set(hashes), set(lock))
        self.assertEqual(modules, ["ffa_child", "ffa_demo"])

    def test_bad_candidate_not_cached(self):
        self.files["ffa-demo"] = self.files["ffa-child"]
        with self.assertRaisesRegex(ValueError, "约束"):
            dependencies(self.requirements, self.cache, download=True)
        self.assertFalse(list(self.cache.iterdir()))

    def test_pip_failures(self):
        for error in (subprocess.TimeoutExpired("pip", 10), OSError("not found")):
            self.fetch.side_effect = error
            with self.assertRaisesRegex(ValueError, "pip"):
                dependencies(self.requirements, self.cache, download=True)
        self.fetch.side_effect = None
        self.fetch.return_value = SimpleNamespace(returncode=1, stderr=b"No matching distribution secret")
        with self.assertRaisesRegex(ValueError, "PyPI") as caught:
            dependencies(self.requirements, self.cache, download=True)
        self.assertNotIn("secret", str(caught.exception))

    def test_native_plan_and_host_verification(self):
        with patch("fat_fish_management.plugin_download.native_plan",
                   return_value=SimpleNamespace(missing_names=set())) as plan:
            lock, wheels = resolve(["packaging"], self.cache, download=True)
            plan.assert_called_once_with(["packaging"])
            self.assertIn("packaging", lock)
            self.assertFalse(wheels)
        self.fetch.assert_not_called()

    def test_offline_and_host_conflicts(self):
        with patch.dict(os.environ, {"PIP_NO_INDEX":"1"}):
            with self.assertRaisesRegex(ValueError, "ffa-child.*ffa-demo"):
                resolve(["ffa-demo", "ffa-child"], self.cache, download=True)
        for bad in ("re>=1", "re[extra]", "packaging<0", "astrbot==0", "pkg @ https://example.org/wheel"):
            with self.assertRaises(ValueError):
                resolve([bad], self.cache, download=True)
        self.fetch.assert_not_called()

    def test_stdlib_is_not_installed_from_pypi(self):
        with patch("fat_fish_management.plugin_download.native_plan", return_value=None) as plan:
            self.assertEqual(resolve(["re", "json"], self.cache, download=True), ({}, {}))
            self.assertIn("packaging", resolve(["re", "packaging"], self.cache, download=True)[0])
        plan.assert_called_once_with(["packaging"])
        self.fetch.assert_not_called()

    def test_native_pip_uses_interpreter_tags(self):
        resolve(["ffa-demo"], self.cache, download=True)
        args = self.fetch.call_args.args[0]
        self.assertNotIn("--platform", args)
        self.assertNotIn("--abi", args)
        self.assertIn("--only-binary=:all:", args)

    def test_explicit_test_label_only(self):
        self.requirements.write_text("# 测试框架（异步）\npytest-asyncio<0\npackaging\n", encoding="utf8")
        self.assertEqual(set(dependencies(self.requirements)[0]), {"packaging"})
        self.requirements.write_text("pytest-asyncio<0\n", encoding="utf8")
        with self.assertRaises(ValueError):
            dependencies(self.requirements)
