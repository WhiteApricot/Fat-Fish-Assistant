import importlib.util
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("xhs_runtime", ROOT / "scripts/services/xhs_runtime.py")
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)


class Runtime(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=ROOT)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.current = self.root / "venv"
        self.previous = self.root / "venv.previous"
        self.stage = self.root / "stage"
        self.stage.mkdir()
        self.incoming = self.stage / "runtime"

    @staticmethod
    def environment(path, version):
        path.mkdir()
        (path / "pyvenv.cfg").touch()
        (path / runtime.MARKER).write_text(json.dumps(dict(runtime.LOCK, commit=version)), encoding="ascii")

    def test_sources_are_pinned(self):
        self.assertEqual(runtime.LOCK["license"], "Apache-2.0")
        self.assertIn("NOTICE", runtime.LOCK["files"])
        self.assertIn("LICENSE", runtime.LOCK["files"])
        self.assertEqual(len(runtime.LOCK["files"]), 12)
        selected = list(runtime.selected_wheels())
        self.assertEqual(len(selected), 12)
        for filename, digest in selected:
            self.assertNotIn("playwright", filename)
            self.assertRegex(digest, "^[0-9a-f]{64}$")
        source = self.root / "source"
        bad = source / next(iter(runtime.LOCK["files"]))
        bad.parent.mkdir(parents=True)
        bad.write_text("tampered", encoding="ascii")
        with self.assertRaisesRegex(ValueError, "Digest mismatch"):
            runtime.sdk_files(self.stage, source)

    def test_foreign_venv_untouched(self):
        self.current.mkdir()
        (self.current / "pyvenv.cfg").touch()
        with self.assertRaises(ValueError):
            runtime.switch(self.current, self.previous, None, self.stage)
        self.assertTrue((self.current / "pyvenv.cfg").exists())

    def test_checkout_line_endings_have_same_digest(self):
        sample = b"line one\nline two\n"
        source = self.root / "source"
        source.mkdir()
        with patch.dict(runtime.LOCK, files={"NOTICE": hashlib.sha256(sample).hexdigest()}):
            for eol in (b"\r\n", b"\n"):
                (source / "NOTICE").write_bytes(sample.replace(b"\n", eol))
                runtime.sdk_files(self.stage, source)
                self.assertEqual((self.stage / "xhs_cli/NOTICE").read_bytes(), sample)

    def test_pip_belongs_to_venv(self):
        with patch.object(runtime.subprocess, "run") as process:
            runtime.install_wheels(self.incoming, self.root, self.stage)
        argv = process.call_args.args[0]
        self.assertEqual(argv[0], str(runtime.interpreter(self.incoming)))
        self.assertIn("--no-index", argv)
        self.assertIn("--require-hashes", argv)

    def test_switch_failure_preserves_both(self):
        for folder, version in ((self.current, "current"), (self.previous, "older"), (self.incoming, "new")):
            self.environment(folder, version)
        with patch.object(runtime, "probe", side_effect=ValueError("bad worker")):
            with self.assertRaisesRegex(ValueError, "bad worker"):
                runtime.switch(self.current, self.previous, self.incoming, self.stage)
        self.assertEqual(runtime.managed(self.current)["commit"], "current")
        self.assertEqual(runtime.managed(self.previous)["commit"], "older")

    def test_upgrade_rollback_remove(self):
        account = self.root / "account.json"
        account.write_text("untouched", encoding="ascii")
        self.environment(self.current, "current")
        self.environment(self.incoming, "new")
        with patch.object(runtime, "probe"):
            runtime.switch(self.current, self.previous, self.incoming, self.stage)
            self.assertEqual(runtime.managed(self.current)["commit"], "new")
            runtime.switch(self.current, self.previous, self.previous, self.stage)
            self.assertEqual(runtime.managed(self.current)["commit"], "current")
            self.assertEqual(runtime.managed(self.previous)["commit"], "new")
        runtime.switch(self.current, self.previous, None, self.stage)
        self.assertFalse(self.current.exists())
        self.assertFalse(self.previous.exists())
        self.assertEqual(account.read_text(encoding="ascii"), "untouched")
