"""Desktop URLs follow the Windows HTTP association without exposing credentials."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from fat_fish_management import desktop_controls as desk


class DesktopBrowser(TestCase):
    def test_refresh_only_after_local_verification(self):
        from fat_fish_management import dashboard_login as auth
        with TemporaryDirectory() as temp, patch("tkinter.Tk") as window, \
                patch("tkinter.simpledialog.askstring", side_effect=[None, "bad", "test"]) as ask, \
                patch("tkinter.messagebox.showwarning") as warning, \
                patch.object(auth, "update_password", side_effect=[auth.DashboardLoginRequired(), "session"]) as update, \
                patch.object(auth, "login_url", return_value="verified") as login:
            root = Path(temp)
            (root / "data").mkdir()
            (root / "data/cmd_config.json").write_text('{"dashboard":{"host":"127.0.0.1","port":16185}}')
            self.assertEqual(desk._refresh_login(root), "http://127.0.0.1:16185/")
            update.assert_not_called()
            self.assertEqual(desk._refresh_login(root), "http://127.0.0.1:16185/")
            warning.assert_called_once()
            login.assert_not_called()
            self.assertEqual(desk._refresh_login(root), "verified")
            login.assert_called_once_with(root, "session")
            self.assertEqual(window.return_value.destroy.call_count, 3)
            self.assertEqual(ask.call_args.kwargs["show"], "*")

    def test_use_system_handler(self):
        with patch.object(desk, "os", SimpleNamespace(name="nt")) as win:
            opened = []
            win.startfile = opened.append
            for url in ("http://127.0.0.1:6099/", "http://127.0.0.1:16185/#/login?ticket=test"):
                desk.open_loopback(url)
                self.assertEqual(opened[-1], url)
            for url in ("http://localhost:6099/", "http://bad@127.0.0.1/", "file:///tmp"):
                with self.assertRaises(ValueError):
                    desk.open_loopback(url)

    def test_llbot_opens_local_page_without_secret(self):
        with patch.object(desk, "open_loopback") as browser:
            desk.open_llbot(Path("unused"), 3080)
            browser.assert_called_once_with("http://127.0.0.1:3080/")
