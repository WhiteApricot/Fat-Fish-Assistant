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

    def test_token_only_via_stdin(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "private").mkdir()
            (root / "private/snowluma-console.dpapi").write_bytes(b"protected")
            win = SimpleNamespace(name="nt", startfile=lambda url: opened.append(url))
            opened = []
            with patch.object(desk, "os", win), patch.object(desk, "_http_browser", return_value=None) as browser, \
                    patch.object(desk.subprocess, "CREATE_NO_WINDOW", 0, create=True), \
                    patch.object(desk.subprocess, "run") as run, \
                    patch("fat_fish.core.local_credentials._crypt", return_value=b"secret-token") as decrypt:
                desk.open_snowluma(root, 6099)
                decrypt.assert_not_called()
                browser.return_value = "Browser Path/browser.exe"
                desk.open_snowluma(root, 6099)
                self.assertEqual(opened, ["http://127.0.0.1:6099/"] * 2)
                run.assert_called_once()
                self.assertEqual(run.call_args.kwargs["input"], "secret-token")
                args = run.call_args.args[0]
                self.assertNotIn("secret-token", str(args))
                self.assertEqual(args[-4:], ["-Port", "6099", "-BrowserPath", browser.return_value])
