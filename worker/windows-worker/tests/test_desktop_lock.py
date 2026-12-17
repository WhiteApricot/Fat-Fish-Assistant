import struct
from unittest import TestCase
from unittest.mock import Mock, patch

from PIL import Image, ImageGrab

from fat_fish_worker import device
from fat_fish_worker.policy import WorkError


class DesktopLockTests(TestCase):
    def test_wts_requires_level_one_active_and_explicitly_unlocked(self):
        def sample(level, session, state, flags):
            # The Windows ABI puts the Level1 union at offset 8 and its flags at offset 16.
            return struct.pack("<I4xIii4x", level, session, state, flags)

        self.assertTrue(device._unlocked_session_info(sample(1, 3, 0, 1), 3))
        for level, session, state, flags in ((1, 3, 0, 0), (1, 3, 0, -1), (1, 3, 4, 1),
                                             (2, 3, 0, 1), (1, 4, 0, 1)):
            self.assertFalse(device._unlocked_session_info(sample(level, session, state, flags), 3))
        self.assertFalse(device._unlocked_session_info(sample(1, 3, 0, 1)[:16], 3))
        self.assertFalse(device._unlocked_session_info(sample(1, 0, 0, 1), 0))

    def test_only_windows_lock_screen_binary_paths_are_considered(self):
        root = r"C:\Windows"
        self.assertTrue(device._is_lock_screen_image(r"c:\windows\SYSTEM32\logonui.exe", root))
        self.assertTrue(device._is_lock_screen_image(
            r"C:\Windows\SystemApps\Microsoft.LockApp_cw5n1h2txyewy\LockApp.exe", root))
        self.assertFalse(device._is_lock_screen_image(r"C:\Users\Tester\bin\LogonUI.exe", root))
        self.assertFalse(device._is_lock_screen_image(r"C:\Windows\System32\notepad.exe", root))

    def test_lock_state_wins_even_when_input_desktop_has_default_name(self):
        api = Mock()
        with patch.object(device, "_windows", return_value=api), \
                patch.object(device, "_interactive_session_unlocked", side_effect=[False, True, True]), \
                patch.object(device, "_default_input_desktop", return_value=True) as desktop, \
                patch.object(device, "_lock_screen_foreground", side_effect=[True, False]):
            self.assertFalse(device.desktop_ready())
            desktop.assert_not_called()
            self.assertFalse(device.desktop_ready())
            self.assertTrue(device.desktop_ready())

    def test_lock_after_encoding_does_not_publish_screenshot(self):
        artifacts = Mock()
        with patch.object(device, "desktop_ready", side_effect=[True, True, False]), \
                patch.object(ImageGrab, "grab", return_value=Image.new("RGB", (64, 32))):
            with self.assertRaisesRegex(WorkError, "desktop_locked"):
                device.capture({}, {"target": "primary", "describe": True}, artifacts)
        artifacts.publish.assert_not_called()

    def test_describe_returns_only_primary_image_and_dimensions(self):
        artifacts = Mock()
        artifacts.publish.return_value = "screen.jpg"
        with patch.object(device, "desktop_ready", return_value=True), \
                patch.object(ImageGrab, "grab", return_value=Image.new("RGB", (2880, 1800))) as grab, \
                patch("subprocess.run", side_effect=AssertionError):
            result = device.capture({}, {"target": "primary", "describe": True}, artifacts)
        grab.assert_called_once_with(all_screens=False)
        self.assertEqual(result, {"artifact": "screen.jpg", "width": 1440, "height": 900})
