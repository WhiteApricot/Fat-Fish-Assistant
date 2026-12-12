"""Exercise window-bound Windows UI Automation against a sacrificial WPF window."""
import asyncio
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fat_fish_worker.device import _window, _windows, desktop_ready
from fat_fish_worker.engines import EngineError
from fat_fish_worker.native_cua import bind_window, execute_registered
from fat_fish_worker.policy import WorkError

FIXTURE = r"""
Add-Type -AssemblyName PresentationFramework
$view = [Windows.Markup.XamlReader]::Parse(@'
<Window xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation" Title="FFA Work synthetic CUA fixture" Width="330" Height="300" Left="70" Top="70">
<StackPanel>
<TextBox Name="ProbeText" AutomationProperties.AutomationId="probe-text" Text="before"/>
<Button Name="ProbeButton" AutomationProperties.AutomationId="probe-button" Content="Apply"/>
<TextBlock Name="ResultMark" AutomationProperties.AutomationId="probe-result" Text="initial"/>
<PasswordBox AutomationProperties.AutomationId="probe-password" Password="synthetic-secret"/>
<ScrollViewer Name="ProbeScroll" AutomationProperties.AutomationId="probe-scroll" Height="80" VerticalScrollBarVisibility="Visible">
  <Border Height="700"><TextBlock Text="Scroll fixture"/></Border>
</ScrollViewer>
<TextBlock Name="ScrollMark" AutomationProperties.AutomationId="probe-scroll-state" Text="initial"/>
</StackPanel>
</Window>
'@)
$button = $view.FindName('ProbeButton')
$button.Add_Click({ $view.FindName('ResultMark').Text = $view.FindName('ProbeText').Text })
$view.FindName('ProbeScroll').Add_ScrollChanged({
    $view.FindName('ScrollMark').Text = if ($view.FindName('ProbeScroll').VerticalOffset -gt 0) { 'scrolled' } else { 'at-start' }
})
$view.Add_Loaded({ [void]$view.Activate() })
[void]$view.ShowDialog()
"""


@unittest.skipUnless(os.name == "nt" and os.getenv("FFA_WORK_CUA_TEST") == "1",
                     "requires a Windows session and explicit permission to show a fixture")
class BoundWindowsAutomationTests(unittest.IsolatedAsyncioTestCase):
    async def test_covered_and_minimized_targets_do_not_take_focus(self):
        if not desktop_ready():
            self.skipTest("Windows interactive desktop is unavailable")
        with tempfile.TemporaryDirectory() as folder:
            powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
            apps = []
            api = _windows()
            api.GetForegroundWindow.restype = wintypes.HWND

            async def launch(name, script, title):
                fixture = Path(folder) / name
                fixture.write_text(script, encoding="utf-8")
                app = subprocess.Popen([str(powershell), "-NoProfile", "-STA", "-File", str(fixture)],
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
                apps.append(app)
                window = {"title": title, "executable": str(powershell)}
                async with asyncio.timeout(12):
                    while True:
                        if app.poll() is not None:
                            self.fail(f"{name} exited before presenting its window")
                        try:
                            handle, pid = _window({"windows": {"test": window}}, "test")
                            if handle and pid == app.pid:
                                return window, handle
                        except WorkError:
                            pass
                        await asyncio.sleep(.05)

            async def progress(_state):
                pass

            context = SimpleNamespace(live=lambda: True, progress=progress)
            try:
                target, target_hwnd = await launch("target.ps1", FIXTURE, "FFA Work synthetic CUA fixture")
                cover_title = "FFA Work synthetic foreground fixture"
                cover_script = FIXTURE.replace(target["title"], cover_title).replace(
                    'Width="330" Height="300"', 'Width="560" Height="520" Topmost="True"')
                cover, cover_hwnd = await launch("cover.ps1", cover_script, cover_title)
                self.assertNotEqual(target_hwnd, cover_hwnd)
                await asyncio.sleep(.8)
                self.assertTrue(api.GetForegroundWindow())
                self.assertNotEqual(target_hwnd, api.GetForegroundWindow())
                identity = bind_window(target, context)

                async def execute(action, arguments):
                    operation = asyncio.create_task(
                        execute_registered(target, action, arguments, context, expected_window=identity))
                    took_focus = False
                    while not operation.done():
                        took_focus |= api.GetForegroundWindow() == target_hwnd
                        await asyncio.sleep(.025)
                    try:
                        return await operation
                    finally:
                        self.assertFalse(took_focus or api.GetForegroundWindow() == target_hwnd)

                observed = await execute("observe", {})
                entries = {e["id"]: e["name"] for e in observed["elements"]}
                self.assertIn("probe-text", entries)
                self.assertNotIn("probe-password", entries)
                with self.assertRaisesRegex(EngineError, "target_changed"):
                    await execute("type", {"id": "probe-password", "text": "changed"})
                await execute("type", {"id": "probe-text", "text": "FFA_CUA_BACKGROUND_OK"})
                await execute("click", {"id": "probe-button"})
                await execute("scroll", {"id": "probe-scroll", "direction": "down"})
                final = {e["id"]: e["name"] for e in (await execute("observe", {}))["elements"]}
                self.assertEqual(final["probe-result"], "FFA_CUA_BACKGROUND_OK")
                self.assertEqual(final["probe-scroll-state"], "scrolled")
                foreground_elements = await execute_registered(cover, "observe", {}, context)
                self.assertEqual(next(e["name"] for e in foreground_elements["elements"] if e["id"] == "probe-result"),
                                 "initial")
                api.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
                api.IsIconic.argtypes = (wintypes.HWND,)
                api.ShowWindow(target_hwnd, 7)
                self.assertTrue(api.IsIconic(target_hwnd))
                await execute("type", {"id": "probe-text", "text": "FFA_CUA_MINIMIZED_OK"})
                await execute("click", {"id": "probe-button"})
                await execute("scroll", {"id": "probe-scroll", "direction": "up"})
                minimized = {e["id"]: e["name"] for e in (await execute("observe", {}))["elements"]}
                self.assertEqual(minimized["probe-result"], "FFA_CUA_MINIMIZED_OK")
                self.assertEqual(minimized["probe-scroll-state"], "at-start")
                self.assertTrue(api.IsIconic(target_hwnd))
                self.assertNotEqual(api.GetForegroundWindow(), target_hwnd)
                with patch("fat_fish_worker.native_cua._active_session", return_value=False):
                    with self.assertRaisesRegex(EngineError, "desktop_locked"):
                        await execute("observe", {})
                with self.assertRaisesRegex(EngineError, "target_changed"):
                    await execute_registered(target, "observe", {}, context,
                                             expected_window=(*identity[:-1], identity[-1] + 1))
                context.live = lambda: False
                with self.assertRaisesRegex(EngineError, "permission_denied"):
                    await execute("click", {"id": "probe-button"})
            finally:
                for app in reversed(apps):
                    if app.poll() is None:
                        app.terminate()
                    await asyncio.to_thread(app.wait, 5)
