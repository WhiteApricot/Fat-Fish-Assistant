[CmdletBinding()]
param(
    [ValidateSet('start', 'stop')][string]$Action = 'start',
    [string]$LocalRoot,
    [ValidateSet('balanced', 'strict')][string]$Durability = 'balanced',
    [switch]$SaveSnowLumaCredential
)
$ErrorActionPreference = 'Stop'

function Get-Listener([int]$Port) {
    @(Get-NetTCPConnection -LocalAddress '127.0.0.1' -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
}

function Get-HostProcess {
    if (!(Test-Path -LiteralPath $marker)) { return }
    $processId = [int](Get-Content -LiteralPath $marker -Raw)
    $process = Get-CimInstance Win32_Process -Filter "ProcessId=$processId"
    $command = ([string]$process.CommandLine).Replace("/", [IO.Path]::DirectorySeparatorChar)
    if ($process -and $command -like "*$worker*" -and $command -like "*$instance*") { return $process }
}

function Save-ConsoleCredential([string]$Path) {
    Add-Type -AssemblyName System.Security
    $secure = Read-Host 'SnowLuma console credential' -AsSecureString
    if (!$secure.Length) { throw 'SnowLuma console credential is empty.' }
    $buffer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try {
        $bytes = [Text.Encoding]::UTF8.GetBytes([Runtime.InteropServices.Marshal]::PtrToStringBSTR($buffer))
        $cipher = [Security.Cryptography.ProtectedData]::Protect(
            $bytes, $null, [Security.Cryptography.DataProtectionScope]::CurrentUser
        )
        [IO.File]::WriteAllText($Path, [Convert]::ToBase64String($cipher))
    } finally {
        if ($bytes) { [Array]::Clear($bytes, 0, $bytes.Length) }
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($buffer)
        $secure.Dispose()
    }
}

function Open-SnowConsole([int]$Port, [string]$CredentialFile) {
    Start-Process "http://127.0.0.1:$Port/"
    if (!(Test-Path -LiteralPath $CredentialFile -PathType Leaf)) {
        Write-Host 'No Windows-encrypted SnowLuma credential is stored. Sign in in the browser.'
        return
    }
    Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes
    $scope = [Windows.Automation.TreeScope]::Descendants
    $all = [Windows.Automation.Condition]::TrueCondition
    $valuePattern = [Windows.Automation.ValuePattern]::Pattern
    $loginName = '进入控制台'
    $expected = "^(?:http://)?127[.]0[.]0[.]1:${Port}/?$"
    for ($attempt = 0; $attempt -lt 10; $attempt++) {
        foreach ($browser in (Get-Process chrome,msedge -ErrorAction SilentlyContinue |
                Where-Object { $_.MainWindowHandle -and $_.MainWindowTitle -match 'SnowLuma' })) {
            $window = [Windows.Automation.AutomationElement]::FromHandle($browser.MainWindowHandle)
            $documents = $window.FindAll($scope, $all) | Where-Object {
                $_.Current.ControlType -eq [Windows.Automation.ControlType]::Document -and !$_.Current.IsOffscreen
            }
            foreach ($document in $documents) {
                $address = $null
                if (!$document.TryGetCurrentPattern($valuePattern, [ref]$address) -or $address.Current.Value -notmatch $expected) { continue }
                $fields = @($document.FindAll($scope, $all) | Where-Object { !$_.Current.IsOffscreen })
                $secret = @($fields | Where-Object { $_.Current.IsPassword -and $_.Current.ControlType -eq [Windows.Automation.ControlType]::Edit })
                $submit = @($fields | Where-Object {
                    $_.Current.ControlType -eq [Windows.Automation.ControlType]::Button -and
                    $_.Current.Name -in @($loginName, 'Enter Console', 'Enter console', 'Sign in')
                })
                if ($secret.Count -ne 1 -or $submit.Count -ne 1) { continue }
                Add-Type -AssemblyName System.Security
                $cipher = [Convert]::FromBase64String((Get-Content -LiteralPath $CredentialFile -Raw).Trim())
                $secretBytes = [Security.Cryptography.ProtectedData]::Unprotect(
                    $cipher, $null, [Security.Cryptography.DataProtectionScope]::CurrentUser
                )
                try {
                    $field = $secret[0].GetCurrentPattern($valuePattern)
                    $field.SetValue([Text.Encoding]::UTF8.GetString($secretBytes))
                    Start-Sleep -Milliseconds 250
                    if (!$submit[0].Current.IsEnabled) {
                        Add-Type -AssemblyName System.Windows.Forms
                        $secret[0].SetFocus()
                        [Windows.Forms.SendKeys]::SendWait('{END} {BACKSPACE}')
                        Start-Sleep -Milliseconds 250
                    }
                    if ($submit[0].Current.IsEnabled) {
                        $submit[0].GetCurrentPattern([Windows.Automation.InvokePattern]::Pattern).Invoke()
                        Write-Host 'SnowLuma console credential submitted in the browser.'
                    } else {
                        Write-Host 'SnowLuma credential filled. Submit it in the browser if prompted.'
                    }
                } finally {
                    [Array]::Clear($secretBytes, 0, $secretBytes.Length)
                }
                return
            }
        }
        Start-Sleep -Milliseconds 400
    }
    Write-Host 'SnowLuma opened. If the login page remains, use a visible Chrome or Edge window.'
}

function Wait-Condition([scriptblock]$Check, [int]$Seconds, [string]$Failure) {
    $deadline = [DateTime]::UtcNow.AddSeconds($Seconds)
    do {
        if (& $Check) { return }
        Start-Sleep -Seconds 1
    } while ([DateTime]::UtcNow -lt $deadline)
    throw $Failure
}

$mutex = $null
$held = $false
try {
    if (!$LocalRoot) { $LocalRoot = Join-Path (Split-Path -Parent $PSScriptRoot) 'Fat-Fish-Assistant.local' }
    $root = (Resolve-Path -LiteralPath $LocalRoot).Path
    $instance = Join-Path $root 'active\ffa-n01-live\instance'
    $private = Join-Path $instance 'private'
    $marker = Join-Path $private 'RUNNING'
    $worker = Join-Path $PSScriptRoot 'fat_fish_management\run_chat.py'
    $logs = Join-Path $instance 'logs'
    $configPath = Join-Path $instance 'data\cmd_config.json'
    if (!(Test-Path -LiteralPath $configPath -PathType Leaf)) { throw "Instance configuration missing: $configPath" }
    $sha = [Security.Cryptography.SHA256]::Create()
    try {
        $scope = [BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($instance.ToUpperInvariant()))).Replace('-', '')
    } finally { $sha.Dispose() }
    $mutex = New-Object Threading.Mutex($false, "Local\FFA-Local-$scope")
    try { $held = $mutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $held = $true }
    if (!$held) { throw 'Another FFA launcher is active for this instance.' }

    if ($Action -eq 'stop') {
        if (Get-HostProcess) {
            New-Item -ItemType File -Path (Join-Path $private 'STOP') -Force | Out-Null
            Wait-Condition { !(Test-Path -LiteralPath $marker) } 45 'FFA did not shut down cleanly. Check the instance logs.'
        }
        Write-Host 'FFA host stopped. SnowLuma stays available for the next start.'
        exit 0
    }

    $config = Get-Content -LiteralPath $configPath -Raw | ConvertFrom-Json
    $dashboardPort = [int]$config.dashboard.port
    $qq = @($config.platform | Where-Object { $_.type -eq 'aiocqhttp' -and $_.enable })
    if ($dashboardPort -lt 1 -or $config.dashboard.host -ne '127.0.0.1' -or
        $qq.Count -ne 1 -or !$qq[0].ws_reverse_token -or !$qq[0].ws_reverse_port) {
        throw 'Expected a loopback Dashboard and one configured, token-protected QQ adapter.'
    }
    $python = Join-Path $root 'qq-regression\ffa\envs\core-bcfbdbfc5f76\Scripts\python.exe'
    $snow = Join-Path $root 'qq-regression\snowluma-v2.4.2'
    $node = Join-Path $snow 'node.exe'
    $nodeEntry = Join-Path $snow 'index.mjs'
    $nodeConfig = Get-Content -LiteralPath (Join-Path $snow 'config\runtime.json') -Raw | ConvertFrom-Json
    $snowPort = [int]$nodeConfig.webuiPort
    if ($snowPort -lt 1 -or $nodeConfig.webuiHost -ne '127.0.0.1') { throw 'Expected SnowLuma to use a configured loopback port.' }
    $meta = Get-Content -LiteralPath (Join-Path $instance 'instance.json') -Raw | ConvertFrom-Json
    $dependencies = Join-Path $root 'tmp\ffa-mem0-windows-deps'
    $embeddingCache = Join-Path $root 'cache\ffa-mem0'
    foreach ($path in @($python, $node, $nodeEntry, $worker, $dependencies, $embeddingCache,
            (Join-Path $meta.release 'astrbot\astrbot\core\fat_fish_gateway.py'))) {
        if (!(Test-Path -LiteralPath $path)) { throw "Required dependency missing: $path" }
    }
    $keyFile = Get-Item -LiteralPath (Join-Path $private 'deepseek-key.txt') -ErrorAction SilentlyContinue
    if (!$env:DEEPSEEK_API_KEY -and (!$keyFile -or $keyFile.Length -eq 0)) { throw 'DeepSeek credentials are missing.' }
    New-Item -ItemType Directory -Path $logs -Force | Out-Null

    $hostProcess = Get-HostProcess
    $listeners = @(Get-Listener $dashboardPort)
    if ($hostProcess) {
        if ($listeners.Count -ne 1 -or $listeners[0].OwningProcess -ne $hostProcess.ProcessId) {
            throw 'FFA is running but its Dashboard is not ready. Check the instance logs.'
        }
        Write-Host "FFA host already running (PID $($hostProcess.ProcessId))."
    } elseif ($listeners.Count -or @(Get-Listener ([int]$qq[0].ws_reverse_port)).Count) {
        throw 'FFA Dashboard or OneBot port is held by another process.'
    }

    $env:PYTHONPATH = $dependencies
    $env:FASTEMBED_CACHE_PATH = $embeddingCache
    $env:FFA_CLAIM_DURABILITY = $Durability
    if (!$hostProcess) {
        if (Test-Path -LiteralPath (Join-Path $private 'DIRTY')) { throw 'Previous FFA shutdown was incomplete. Inspect recovery status before starting.' }
        @'
import importlib.util
import os
import sqlite3

names = ("aiocqhttp", "lark_oapi", "mem0", "qdrant_client", "fastembed", "onnxruntime")
missing = [name for name in names if importlib.util.find_spec(name) is None]
if missing:
    raise SystemExit(f"Missing Python modules: {', '.join(missing)}")
if os.environ["FFA_CLAIM_DURABILITY"] == "balanced" and sqlite3.sqlite_version_info < (3, 51, 3):
    raise SystemExit(f"Balanced requires SQLite 3.51.3 or later. Found {sqlite3.sqlite_version}.")
'@ | & $python -B -
        if ($LASTEXITCODE) { throw 'Python, SQLite, or dependency preflight failed.' }
        if (Test-Path -LiteralPath $marker) {
            @'
from contextlib import closing
from pathlib import Path
import sqlite3
import sys

root = Path(sys.argv[1])
names = ("data/data_v4.db", "private/ffa-communication.seen.db", "private/onebot-inbox.sqlite",
         "private/ffa-mem0-identities.sqlite3", "private/ffa-mem0/governance.sqlite3")
for name in names:
    path = root / name
    if path.exists():
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise SystemExit(f"SQLite quick_check failed: {name}")
'@ | & $python -I - $instance
            if ($LASTEXITCODE) { throw 'Recovery database integrity check failed.' }
            Move-Item -LiteralPath $marker -Destination "$marker.stale.$(Get-Date -Format yyyyMMdd-HHmmss)"
        }
    }

    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
    $listeners = @(Get-Listener $snowPort)
    if (!$listeners.Count) {
        $snowJob = Start-Process -FilePath $node -ArgumentList 'index.mjs' -WorkingDirectory $snow -WindowStyle Hidden -PassThru -RedirectStandardOutput "$logs\snow-$stamp.out.log" -RedirectStandardError "$logs\snow-$stamp.err.log"
        Wait-Condition {
            $snowJob.Refresh()
            if ($snowJob.HasExited) { throw "SnowLuma exited. See $logs\snow-$stamp.err.log" }
            [bool](Get-Listener $snowPort)
        } 25 "SnowLuma did not start. See $logs\snow-$stamp.err.log"
        $listeners = @(Get-Listener $snowPort)
    }
    $snowOwner = Get-Process -Id $listeners[0].OwningProcess
    if ($listeners.Count -ne 1 -or $snowOwner.Path -ine $node) { throw 'Configured SnowLuma port belongs to a different process.' }
    Write-Host "SnowLuma ready at http://127.0.0.1:$snowPort"

    if (!$hostProcess) {
        $arguments = @('-u', '-B', '-X', 'utf8', ('"{0}"' -f $worker), '--instance', ('"{0}"' -f $instance))
        $job = Start-Process -FilePath $python -ArgumentList $arguments -WorkingDirectory $instance -WindowStyle Hidden -PassThru -RedirectStandardOutput "$logs\ffa-$stamp.out.log" -RedirectStandardError "$logs\ffa-$stamp.err.log"
        Write-Host "Starting FFA with $Durability SQLite. Logs: $logs"
        Wait-Condition {
            $job.Refresh()
            if ($job.HasExited) { throw "FFA exited. See $logs\ffa-$stamp.err.log" }
            $owner = Get-HostProcess
            $ports = @(Get-Listener $dashboardPort)
            $owner -and $ports.Count -eq 1 -and $ports[0].OwningProcess -eq $owner.ProcessId
        } 180 "FFA startup timed out. See $logs\ffa-$stamp.err.log"
    }
    Write-Host "FFA ready at http://127.0.0.1:$dashboardPort"
    $credentialFile = Join-Path $private 'snowluma-webui.credential'
    if ($SaveSnowLumaCredential) { Save-ConsoleCredential $credentialFile }
    try { Open-SnowConsole $snowPort $credentialFile }
    catch { Write-Warning ('Could not fill the SnowLuma credential in the browser ({0}, line {1}). FFA remains ready.' -f $_.Exception.GetType().Name, $_.InvocationInfo.ScriptLineNumber) }
    Write-Host "If QQ is offline, sign in to desktop QQ and inject it in SnowLuma."
} catch {
    [Console]::Error.WriteLine("FFA local launcher: $($_.Exception.Message)")
    exit 1
} finally {
    if ($held) { $mutex.ReleaseMutex() }
    if ($mutex) { $mutex.Dispose() }
}
