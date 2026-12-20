"""Activate only the verified Store app. The desktop is never owned by the task's process job."""
import asyncio
import os
from pathlib import Path
import re

from .codex import _STORE_EXE, _STORE_FAMILY, _STORE_REGISTRATION, _STORE_SIGNER, _store_query
from .engines import EngineError

_WINDOWS = os.name == "nt"
_APP = "shell:AppsFolder\\" + _STORE_FAMILY + "!App"
_LOCK = asyncio.Lock()
_INSPECT = _STORE_REGISTRATION + r"""
$session = [Diagnostics.Process]::GetCurrentProcess().SessionId
if ($session -eq 0) { exit 2 }
$manifest = Appx\Get-AppxPackageManifest -Package $package.PackageFullName
$apps = @($manifest.Package.Applications.Application | Where-Object { $_.Id -eq 'App' })
if ($apps.Count -ne 1) { exit 3 }
$relative = ([string]$apps[0].Executable).Replace('\','/')
if ($relative -notin @('app/Codex.exe', 'app/ChatGPT.exe')) { exit 3 }
$gui = Join-Path $package.InstallLocation $relative
$signature = Microsoft.PowerShell.Security\Get-AuthenticodeSignature -LiteralPath $gui
if ($signature.Status.ToString() -ne 'Valid' -or !$signature.SignerCertificate) { exit 3 }
$deadline = [DateTime]::UtcNow.AddSeconds($wait)
do {
    $running = @(Get-Process -Name 'Codex','ChatGPT' -ErrorAction SilentlyContinue |
        Where-Object { $_.SessionId -eq $session -and $_.Path -eq $gui }).Count -gt 0
    if ($running -or [DateTime]::UtcNow -ge $deadline) { break }
    Start-Sleep -Milliseconds 250
} while ($true)
[PSCustomObject]@{
    gui = $gui
    running = $running
    signer = $signature.SignerCertificate.GetNameInfo(
        [Security.Cryptography.X509Certificates.X509NameType]::SimpleName, $false)
} | ConvertTo-Json -Compress
"""


async def _running(package, *, wait=False):
    # Static scripts, without any values supplied by a chat message or workspace.
    row = await _store_query(("$wait = 6\n" if wait else "$wait = 0\n") + _INSPECT)
    if (not isinstance(row, dict) or row.get("signer") != _STORE_SIGNER
            or type(row.get("running")) is not bool or not isinstance(row.get("gui"), str)):
        raise EngineError("codex_store_untrusted")
    gui = Path(row["gui"])
    # Store registration can use a WindowsApps junction when the package is on another drive.
    # Permit that exact package relocation, never redirects of the app directory or executable.
    if (not gui.is_absolute() or gui.name not in {"Codex.exe", "ChatGPT.exe"}
            or gui.parent.name != "app" or gui.parent.parent.name != package.name):
        raise EngineError("codex_store_untrusted")
    try:
        if (gui.parent.parent.resolve(strict=True) != package or not gui.is_file()
                or gui.resolve(strict=True) != package / "app" / gui.name):
            raise EngineError("codex_store_untrusted")
    except OSError:
        raise EngineError("native_app_unavailable") from None
    return row["running"]


def _check(context):
    if not context.authorized() or hasattr(context, "live") and not context.live():
        raise EngineError("permission_denied")


async def ensure_desktop(options, binary, context):
    """Called only for persistent tasks, after the CLI and model have been verified."""
    desktop = options.get("desktop", {})
    if (not _WINDOWS or options.get("app_verified") is not True or not isinstance(desktop, dict)
            or options.get("start_when_closed", True) is not True
            or desktop.get("start_when_closed", True) is not True):
        return
    # A stand-alone CLI is not evidence of a matching desktop installation.
    binary = Path(binary)
    if len(binary.parents) < 3 or not binary.is_absolute():
        return
    package = binary.parents[2]
    if (binary != package / _STORE_EXE
            or not re.fullmatch(r"OpenAI\.Codex_(?:[0-9]+\.){3}[0-9]+_x64__2p2nqsd0c76g0", package.name)):
        return
    async with _LOCK:
        _check(context)
        running = await _running(package)
        _check(context)
        if not running:
            # The shell activates only this package's main application. No URI handler, goal,
            # thread, workspace, CLI environment or access token is passed to the desktop.
            try:
                await asyncio.to_thread(os.startfile, _APP)
            except OSError:
                raise EngineError("native_app_unavailable") from None
            if not await _running(package, wait=True):
                raise EngineError("native_app_unavailable")
            _check(context)
