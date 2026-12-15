import json
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image

from fat_fish_worker import device, window_capture
from fat_fish_worker.policy import WorkError


class WindowSelection(IsolatedAsyncioTestCase):
    def setUp(self):
        self.rows = [((10, 20, 30), r"C:\bin\Editor.exe", "report.md - Editor"),
                     ((11, 21, 31), r"C:\bin\Editor.exe", "notes.md - Editor"),
                     ((12, 22, 32), r"C:\bin\Browser.exe", "Private Editor review")]
        self.artifacts = Mock()
        self.ask = AsyncMock(return_value="2")
        self.enterContext(patch.object(device, "desktop_ready", return_value=True))
        self.records = self.enterContext(patch.object(device, "_window_records", return_value=self.rows))
        self.bound = self.enterContext(patch.object(device, "_window", return_value=(11, 21)))
        self.run = self.enterContext(patch.object(window_capture.scripts, "run_process", new_callable=AsyncMock))
        self.run.return_value = dict(returncode=0, stdout=b'{"identity":[11,21]}\nfixture')

    async def capture(self, target, *, shared=False, describe=True):
        return await window_capture.capture({}, dict(target=target, describe=describe), self.artifacts,
                                            shared, lambda: True, request_input=self.ask)

    async def test_only_matching_apps_selectable(self):
        result = await self.capture("window:EDITOR")
        self.assertTrue(result["window_target"])
        self.assertNotIn("Private", self.ask.await_args.args[1]["prompt"])
        sent, key, shared, describe = json.loads(self.run.await_args.kwargs["process_input"])
        self.assertEqual(sent["windows"][key]["_binding"], [11, 21, 31])
        self.assertTrue(describe and not shared)
        self.artifacts.publish_stream.assert_called_once()

    async def test_localized_name_uses_exact_process_not_other_apps_titles(self):
        self.rows.pop(0)
        await window_capture.capture({}, dict(target="window:编辑工具", app_aliases=["Editor"]),
                                     self.artifacts, False, lambda: True, request_input=self.ask)
        self.ask.assert_not_awaited()
        self.assertEqual(device.window_candidates("Editor", ["Browser"])[0]["_binding"][0], 11)
        self.assertFalse(device.window_candidates("编辑工具", ["Edit"]))
        with self.assertRaises(WorkError):
            device.window_candidates("编辑工具", ["../Editor"])

    async def test_unique_and_ambiguous_caption(self):
        self.rows.pop(0)
        await self.capture("editor.exe")
        self.ask.assert_not_awaited()
        self.ask.return_value = "1"
        await self.capture("notes.md")
        self.ask.assert_awaited_once()
        self.assertNotIn("Private", self.ask.await_args.args[1]["prompt"])

    async def test_no_guess_on_missing_invalid_or_shared(self):
        with self.assertRaisesRegex(WorkError, "permission_denied"):
            await self.capture("Editor", shared=True, describe=False)
        self.records.assert_not_called()
        with self.assertRaisesRegex(WorkError, "target_missing"):
            await self.capture("absent")
        self.ask.return_value = "3"
        with self.assertRaisesRegex(WorkError, "invalid_argument"):
            await self.capture("Editor")
        self.run.assert_not_awaited()

    async def test_recheck_before_publish(self):
        self.bound.return_value = (10, 20)
        with self.assertRaisesRegex(WorkError, "target_changed"):
            await self.capture("editor")
        self.artifacts.publish_stream.assert_not_called()

    @patch.object(device, "visible_editor_text", return_value=[])
    def test_describe_uses_bound_image_only(self, text):
        with patch.object(device, "_capture_window", return_value=Image.new("RGB", (96, 64))) as image, \
                patch.object(device, "foreground_window", side_effect=AssertionError), \
                patch.object(device, "inspect_frame", return_value={"visible_text": ["notes"]}) as inspect:
            meta, jpeg = window_capture.render({"windows": {"demo": {"title": "Notes"}}}, "demo", False, True)
            self.assertIs(inspect.call_args.args[0], image.return_value)
            self.assertEqual(inspect.call_args.args[1], "Notes")
            self.assertEqual(meta["visible_text"], ["notes"])
            self.assertTrue(jpeg)

    def test_bound_editor_over_ocr(self):
        config = {"windows": {"app": {"title": "Report", "_binding": [11, 21, 31]}}}
        with patch.object(device, "_capture_window", return_value=Image.new("RGB", (96, 64))), \
                patch.object(device, "visible_editor_text", return_value=["body"]) as text, \
                patch.object(device, "inspect_frame", side_effect=AssertionError):
            meta, _ = window_capture.render(config, "app", False, True)
            text.assert_called_once_with((11, 21), 31)
            self.assertEqual(meta["visible_text"], ["body"])

    def test_uia_error_and_stale_identity(self):
        import subprocess
        with patch.dict(device.os.environ, SystemRoot="fixture"), patch.object(device.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, b'["line",0,""]')
            self.assertEqual(device.visible_editor_text((1, 2)), ["line"])
            run.return_value = subprocess.CompletedProcess([], 2)
            self.assertEqual(device.visible_editor_text((1, 2)), [])
            run.return_value = subprocess.CompletedProcess([], 3)
            with self.assertRaisesRegex(WorkError, "target_changed"):
                device.visible_editor_text((1, 2))
