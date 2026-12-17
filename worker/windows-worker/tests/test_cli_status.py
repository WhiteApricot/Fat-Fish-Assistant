import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from fat_fish_worker.__main__ import main
from fat_fish_worker.local_status import history
from fat_fish_worker.store import Store


class ConsoleOutput(io.StringIO):
    def isatty(self):
        return True


class WorkerCLIStatusTests(unittest.TestCase):
    failed_task = "053d9b22-fdd4-41d4-b96b-a533ecaef23a"
    dsh_task = "81b86a25-fc99-4abe-bc90-ecb953aba324"
    session = "ffa-work-81b86a25-fc99-4abe-bc90-ecb953aba324"

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)
        store = Store(self.state / "worker.sqlite3")
        try:
            store.admit(self.failed_task, "fixture1")
            store.event(self.failed_task, "failed", code="target_missing")
            store.admit(self.dsh_task, "fixture2")
            store.event(self.dsh_task, "succeeded", result={"summary": "结果已确认"})
            store.native(self.dsh_task, "dsh", self.session, True)
        finally:
            store.close()

    def test_short_task_reference(self):
        short = self.failed_task[:8].upper()
        for args in [("--status", "--text"), ("--show", short, "--text")]:
            code, output, error = self.call_cli(*args)
            self.assertEqual((code, error), (0, ""))
            self.assertIn(short.lower(), output)
            self.assertNotIn(self.failed_task, output)
        self.assertEqual(json.loads(self.call_cli("--show", short)[1])["task_id"], self.failed_task)
        self.assertIn(self.session, self.call_cli("--open", self.dsh_task[:8])[1])
        store = Store(self.state / "worker.sqlite3")
        try:
            store.admit(self.failed_task[:8] + self.dsh_task[8:], "fixture3")
        finally:
            store.close()
        for action in ["--stop", "--open", "--show"]:
            self.assertIn("匹配多个任务", self.call_cli(action, short)[2])
        self.assertEqual(self.call_cli("--show", short + "fd")[0], 0)
        self.assertEqual(self.call_cli("--show", self.failed_task)[0], 0)

    def call_cli(self, *args, interactive=False):
        stdout = ConsoleOutput() if interactive else io.StringIO()
        stderr = io.StringIO()
        argv = ["Worker.ps1", "--state", str(self.state), *args]
        with patch.object(sys, "argv", argv), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                main()
            except SystemExit as error:
                return error.code, stdout.getvalue(), stderr.getvalue()
        return 0, stdout.getvalue(), stderr.getvalue()

    def test_redirected_and_explicit_json_keep_existing_form(self):
        expected = [{"task_id": row["task_id"], "state": row["state"]} for row in history(self.state)]
        for flags, interactive in (([], False), (["--json"], True)):
            with self.subTest(flags=flags):
                code, stdout, stderr = self.call_cli("--status", *flags, interactive=interactive)
                self.assertEqual((code, json.loads(stdout), stderr), (0, expected, ""))
        code, stdout, stderr = self.call_cli("--show", self.failed_task)
        self.assertEqual((code, json.loads(stdout), stderr),
                         (0, history(self.state, task=self.failed_task)[0], ""))

    def test_interactive_and_explicit_text_translate_task_failure(self):
        for flags, interactive in (([], True), (["--text"], False)):
            with self.subTest(flags=flags):
                code, stdout, stderr = self.call_cli("--status", *flags, interactive=interactive)
                self.assertEqual((code, stderr), (0, ""))
                self.assertIn("执行失败", stdout)
                self.assertIn("未找到指定的文件", stdout)
                self.assertNotIn("target_missing", stdout)
        code, stdout, stderr = self.call_cli("--show", self.failed_task, "--text")
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("原因：未找到指定的文件", stdout)

    def test_dsh_handoff_prints_the_registered_native_session(self):
        code, stdout, stderr = self.call_cli("--open", self.dsh_task)
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("DeepSeek Harness 原生会话编号：" + self.session, stdout)
        self.assertIn("已登记工作区", stdout)

    def test_invalid_command_has_a_chinese_hint(self):
        code, stdout, stderr = self.call_cli("--show", "raw-invalid-input")
        self.assertEqual((code, stdout), (2, ""))
        self.assertIn("任务编号格式有误", stderr)
        self.assertNotIn("raw-invalid-input", stderr)


if __name__ == "__main__":
    unittest.main()
