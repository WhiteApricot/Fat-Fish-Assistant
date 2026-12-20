"""Codex CLI adapter using its documented JSONL and persistent-thread options."""

import asyncio
import base64
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

from .engines import EngineError, EngineResult, process_environment, registered_path, verified_installation


_PROXY_NAMES = frozenset({"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"})
DEFAULT_MODEL = "gpt-6.2-sol"
DEFAULT_EFFORT = "medium"
_STORE_FAMILY = "OpenAI.Codex_2p2nqsd0c76g0"
_STORE_PUBLISHER = "CN=50BDFD77-8903-4850-9FFE-6E8522F64D5B"
_STORE_SIGNER = "OpenAI OpCo, LLC"
_STORE_EXE = Path("app", "resources", "codex.exe")
_STORE_REGISTRATION = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
Import-Module (Join-Path $PSHOME 'Modules/Appx/Appx.psd1')
$registered = @(Appx\Get-AppxPackage -Name 'OpenAI.Codex' -PackageTypeFilter Main |
    Where-Object { $_.Name -eq 'OpenAI.Codex' -and $_.Architecture.ToString() -eq 'X64' })
if ($registered.Count -ne 1 -or $registered[0].Status.ToString() -ne 'Ok') { exit 2 }
$package = $registered[0]
if ($package.PackageFamilyName -ne 'OpenAI.Codex_2p2nqsd0c76g0' -or
    $package.Publisher -ne 'CN=50BDFD77-8903-4850-9FFE-6E8522F64D5B' -or
    $package.SignatureKind.ToString() -ne 'Store' -or $package.IsDevelopmentMode) { exit 3 }
"""
_STORE_QUERY = _STORE_REGISTRATION + r"""
$exe = Join-Path $package.InstallLocation 'app/resources/codex.exe'
if (!(Test-Path -LiteralPath $exe -PathType Leaf)) { exit 2 }
$signature = Microsoft.PowerShell.Security\Get-AuthenticodeSignature -LiteralPath $exe
if ($signature.Status.ToString() -ne 'Valid' -or !$signature.SignerCertificate) { exit 3 }
[PSCustomObject]@{
    family = $package.PackageFamilyName
    publisher = $package.Publisher
    package = $package.PackageFullName
    location = $package.InstallLocation
    signer = $signature.SignerCertificate.GetNameInfo(
        [Security.Cryptography.X509Certificates.X509NameType]::SimpleName, $false)
} | ConvertTo-Json -Compress
"""


async def _store_query(script=_STORE_QUERY):
    if os.name != "nt":
        raise EngineError("codex_store_unavailable")
    from .scripts import run_process

    root = Path(os.environ.get("SystemRoot", "C:/Windows"))
    shell = root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    try:
        async with asyncio.timeout(12):
            result = await run_process([str(shell), "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                                       cwd=shell.parent, env=process_environment(), output_bytes=8192)
        if result["returncode"] == 3:
            raise EngineError("codex_store_untrusted")
        if result["returncode"] != 0:
            raise EngineError("codex_store_unavailable")
        return json.loads(result["stdout"].decode("utf-8-sig"))
    except (OSError, ValueError, TimeoutError):
        raise EngineError("codex_store_unavailable") from None


async def codex_binary(options):
    distribution = options.get("distribution", "fixed")
    if distribution == "fixed":
        return await asyncio.to_thread(verified_installation, options)
    if distribution != "store":
        raise EngineError("invalid_configuration")
    descriptor = await _store_query()
    if (not isinstance(descriptor, dict) or descriptor.get("family") != _STORE_FAMILY
            or descriptor.get("publisher") != _STORE_PUBLISHER or descriptor.get("signer") != _STORE_SIGNER):
        raise EngineError("codex_store_untrusted")
    package, location = descriptor.get("package"), descriptor.get("location")
    if (not isinstance(package, str) or not re.fullmatch(r"OpenAI\.Codex_(?:[0-9]+\.){3}[0-9]+_x64__2p2nqsd0c76g0", package)
            or not isinstance(location, str)):
        raise EngineError("codex_store_untrusted")
    directory = Path(location)
    binary = directory / _STORE_EXE
    if not directory.is_absolute() or directory.name != package:
        raise EngineError("codex_store_untrusted")
    try:
        package_directory = await asyncio.to_thread(directory.resolve, strict=True)
        resolved = await asyncio.to_thread(binary.resolve, strict=True)
        if package_directory.name != package or resolved != package_directory / _STORE_EXE or not resolved.is_file():
            raise EngineError("codex_store_untrusted")
    except OSError:
        raise EngineError("codex_store_unavailable") from None
    return resolved


def _windows_loopback_proxy():
    try:
        import winreg

        path = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            if winreg.QueryValueEx(key, "ProxyEnable")[0] != 1:
                return None
            server = winreg.QueryValueEx(key, "ProxyServer")[0]
    except (ImportError, OSError):
        return None
    if isinstance(server, str) and re.fullmatch(r"(?:127\.0\.0\.1|\[::1\]|localhost):[0-9]{1,5}", server):
        return f"http://{server}"
    return None


def codex_proxy_environment(options):
    names = options.get("proxy_env", [])
    if not isinstance(names, list) or any(not isinstance(name, str) or name not in _PROXY_NAMES for name in names):
        raise EngineError("invalid_proxy_configuration")
    result = {}
    for name in names:
        value = os.environ.get(name)
        if name == "HTTPS_PROXY" and value is None:
            value = _windows_loopback_proxy()
        if not value or len(value) > 2048 or any(character.isspace() or ord(character) < 32 for character in value):
            raise EngineError("invalid_proxy_configuration")
        if name == "NO_PROXY":
            if not re.fullmatch(r"[A-Za-z0-9_.:,\[\]/*-]+", value) or "://" in value:
                raise EngineError("invalid_proxy_configuration")
        else:
            try:
                url = urlsplit(value)
                valid = (url.scheme in {"http", "https", "socks5", "socks5h"} and
                         bool(re.fullmatch(r"[A-Za-z0-9_.:-]+", url.hostname or "")) and
                         url.username is None and url.password is None and url.path in {"", "/"} and
                         not url.query and not url.fragment and not any(part in url.netloc for part in ("\\", "%")) and
                         (url.port is None or url.port > 0))
            except ValueError:
                valid = False
            if not valid:
                raise EngineError("invalid_proxy_configuration")
        result[name] = value
    return result


class CodexEvents:
    def __init__(self):
        self.thread_id = None
        self.stdout = []
        self.completed = False
        self.failed = False

    def observe(self, line):
        try:
            frame = json.loads(line)
        except (UnicodeDecodeError, ValueError):
            return None
        if not isinstance(frame, dict):
            return None
        kind = frame.get("type")
        if kind == "thread.started":
            ident = frame.get("thread_id")
            if not isinstance(ident, str) or not re.fullmatch(r"[0-9a-zA-Z-]{1,128}", ident):
                raise EngineError("invalid_engine_event")
            if self.thread_id not in (None, ident):
                raise EngineError("invalid_engine_event")
            self.thread_id = ident
        elif kind == "turn.completed":
            self.completed = True
        elif kind == "turn.failed":
            self.failed = True
        elif kind == "error":
            # The CLI also emits this event for stream retries. Use the terminal turn event and process exit.
            return None
        elif kind == "item.completed":
            item = frame.get("item")
            if not isinstance(item, dict):
                return None
            if item.get("type") == "agent_message" and isinstance(item.get("text"), str) and item["text"].strip():
                if len(self.stdout) < 32:
                    self.stdout.append(item["text"][:16_000])
            elif item.get("type") in {"command_execution", "file_change", "mcp_tool_call"}:
                return {"engine": "codex", "stage": item["type"], "state": "finished"}
        return None

    def result(self, returncode, persistent):
        if returncode or self.failed or not self.completed or not self.thread_id or not self.stdout:
            raise EngineError("agent_execution_failed")
        return EngineResult(self.stdout[-1], self.thread_id, can_continue=persistent)


async def _server_options(options, persistent):
    binary = await codex_binary(options)
    if binary.suffix.lower() != ".exe":
        raise EngineError("engine_unavailable")
    env = process_environment()
    env.update(codex_proxy_environment(options))
    if persistent:
        if options.get("app_verified") is not True:
            raise EngineError("native_app_unavailable")
        home = registered_path(options.get("codex_home"), directory=True)
    else:
        if options.get("background_home") is None:
            raise EngineError("engine_unavailable")
        home = registered_path(options.get("background_home"), directory=True)
    env["CODEX_HOME"] = str(home)
    return binary, env


def _selection(options, catalog):
    default = options.get("model", DEFAULT_MODEL)
    chosen = options.get("_model") or default
    requested = options.get("_effort")
    row = next((row for row in catalog if row["model"] == chosen), None)
    if row is None and not options.get("_model") and isinstance(options.get("fallback_model"), str):
        chosen = options["fallback_model"]
        row = next((row for row in catalog if row["model"] == chosen), None)
    if row is None:
        raise EngineError("engine_model_unavailable")
    effort = requested or (options.get("effort", DEFAULT_EFFORT) if chosen == default else row["default_effort"])
    if effort not in row["efforts"]:
        raise EngineError("engine_effort_unavailable")
    return chosen, effort


async def codex_models(options, state):
    from .codex_app_server import open_server

    binary, env = await _server_options(options, options.get("app_verified") is True)
    async with open_server(binary, state, env) as server:
        models = await server.models()
    default = options.get("model", DEFAULT_MODEL)
    for row in models:
        row["is_default"] = row["model"] == default
        effort = options.get("effort", DEFAULT_EFFORT)
        if row["is_default"] and effort in row["efforts"]:
            row["default_effort"] = effort
    return models


async def run_codex(options, workspace, goal, mode, context, state, *, runner=None, edit=False, process_factory=None):
    if mode not in ("background", "app"):
        raise EngineError("invalid_agent_request")
    persistent = mode == "app"
    binary, env = await _server_options(options, persistent)
    model = effort = None
    if runner is None:
        from .codex_app_server import open_server

        if persistent:
            async with open_server(binary, workspace, env, context, edit=edit, review=options.get("_review", True),
                                   process_factory=process_factory) as server:
                from .codex_desktop import ensure_desktop

                model, effort = _selection(options, await server.models())
                await ensure_desktop(options, binary, context)
                return await server.run(goal, model, effort, workspace_id=options.get("_workspace_id"),
                                        resume=options.get("_resume"), persistent=True)
        async with open_server(binary, workspace, env, process_factory=process_factory) as server:
            model, effort = _selection(options, await server.models())
        from .scripts import run_process
        runner = run_process
    argv = [str(binary), "-c", 'windows.sandbox="unelevated"']
    if edit:
        argv.extend(["--ask-for-approval", "never", "-c", 'approval_policy="never"',
                     "-c", "sandbox_workspace_write.network_access=false",
                     "-c", "sandbox_workspace_write.writable_roots=[]",
                     "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true",
                     "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
                     "-c", "mcp_servers={}"])
    argv.extend(["exec", "--json", "--sandbox", "workspace-write" if edit else "read-only"])
    if model:
        argv.extend(["--model", model, "-c", f'model_reasoning_effort="{effort}"'])
    if edit:
        argv.extend(["--skip-git-repo-check", "--ignore-user-config", "--ignore-rules"])
    if not persistent:
        argv.append("--ephemeral")
    argv.append("-")
    trace = CodexEvents()

    async def output(line):
        if not context.authorized():
            raise EngineError("permission_denied")
        event = trace.observe(line)
        if event is not None:
            await context.progress(event)

    await context.progress({"engine": "codex", "stage": "started"})
    result = await runner(argv, cwd=Path(workspace), env=env, process_input=goal.encode(), on_stdout=output)
    result = trace.result(result["returncode"], persistent)
    return EngineResult(result.summary, result.session_id, result.can_continue, model=model, effort=effort)


def desktop_url(thread_id):
    if not isinstance(thread_id, str) or not re.fullmatch(r"[0-9a-zA-Z-]{1,128}", thread_id):
        raise EngineError("invalid_engine_event")
    return "codex://threads/" + thread_id
