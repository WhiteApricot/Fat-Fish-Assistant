param(
    [string]$Config = (Join-Path $env:LOCALAPPDATA 'FatFishWorker/config.json'),
    [string]$State = (Join-Path $env:LOCALAPPDATA 'FatFishWorker/state'),
    [switch]$Settings,
    [switch]$Foreground
)
$ErrorActionPreference = 'Stop'

function Stop-WorkerStartup([string]$Message) {
    [Console]::Error.WriteLine($Message)
    exit 1
}

trap {
    Stop-WorkerStartup '无法启动 Worker。请检查安装文件、配置路径和数据目录权限。'
}

function Test-WorkerRunning([string]$LockPath) {
    if (!(Test-Path -LiteralPath $LockPath -PathType Leaf)) { return $false }
    try {
        $lock = [IO.File]::Open($LockPath, 'Open', 'ReadWrite', 'ReadWrite')
        try {
            $lock.Lock(0, 1)
            $lock.Unlock(0, 1)
            return $false
        } finally {
            $lock.Dispose()
        }
    } catch [IO.IOException] {
        if (($_.Exception.HResult -band 0xFFFF) -in @(32, 33)) { return $true }
        throw
    }
}

function Quote-WorkerArgument([string]$Value) {
    # Start-Process joins its arguments into one Windows command line.
    '"' + ($Value -replace '(\\+)$', '$1$1') + '"'
}

$interpreter = Join-Path $PSScriptRoot 'venv/Scripts/python.exe'
if (!(Test-Path -LiteralPath $interpreter -PathType Leaf)) {
    Stop-WorkerStartup 'Worker 的 Python 环境尚未安装。请先安装 Windows Worker。'
}
if (!(Test-Path -LiteralPath $Config -PathType Leaf)) {
    Stop-WorkerStartup "找不到 Worker 配置文件。请检查以下路径：$Config"
}
$Config = (Resolve-Path -LiteralPath $Config).Path
$State = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($State)
New-Item -ItemType Directory -Path $State -Force | Out-Null
$workerLock = Join-Path $State 'worker.lock'
if (Test-WorkerRunning $workerLock) {
    if ($Settings) { [IO.File]::WriteAllText((Join-Path $State 'show-settings'), '') }
    Write-Output 'Worker 已在此数据目录中运行。'
    return
}
if ($Foreground) {
    $previousEncoding = [Console]::OutputEncoding
    try {
        [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
        & $interpreter -X utf8 -u -m fat_fish_worker --config $Config --state $State
        $workerExit = $LASTEXITCODE
    } finally {
        [Console]::OutputEncoding = $previousEncoding
    }
    exit $workerExit
}

try {
    $startupLock = [IO.File]::Open((Join-Path $State 'startup.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
} catch [IO.IOException] {
    if (($_.Exception.HResult -band 0xFFFF) -in @(32, 33)) {
        Write-Output 'Worker 正在此数据目录中启动。'
        return
    }
    throw
}
try {
    if (Test-WorkerRunning $workerLock) {
        Write-Output 'Worker 已在此数据目录中运行。'
        return
    }
    $active = Join-Path $State 'local-control/active'
    $previous = Get-Content -LiteralPath $active -Raw -ErrorAction SilentlyContinue
    $logs = Join-Path $State 'logs'
    New-Item -ItemType Directory -Path $logs -Force | Out-Null
    $run = [DateTime]::UtcNow.ToString('yyyyMMdd-HHmmss') + '-' + [guid]::NewGuid().ToString('N').Substring(0, 8)
    $stdout = Join-Path $logs ("worker-$run.stdout.log")
    $stderr = Join-Path $logs ("worker-$run.stderr.log")
    $command = '-X utf8 -u -m fat_fish_worker --config {0} --state {1}' -f (Quote-WorkerArgument $Config), (Quote-WorkerArgument $State)
    if ($Settings) { $command += ' --settings' }
    $process = Start-Process -FilePath $interpreter -ArgumentList $command -WorkingDirectory $PSScriptRoot `
        -WindowStyle Hidden -RedirectStandardOutput $stdout -RedirectStandardError $stderr -PassThru
    try {
        $timer = [Diagnostics.Stopwatch]::StartNew()
        while ($timer.Elapsed.TotalSeconds -lt 8) {
            if ($process.HasExited) {
                Stop-WorkerStartup "Worker 启动过程中已退出（退出码 $($process.ExitCode)）。请查看日志：$stderr"
            }
            $current = Get-Content -LiteralPath $active -Raw -ErrorAction SilentlyContinue
            if ($current -and $current -ne $previous) {
                Write-Output "Worker 已在后台运行。日志目录：$logs"
                return
            }
            Start-Sleep -Milliseconds 100
        }
        Stop-WorkerStartup "8 秒内未收到 Worker 就绪信号，Worker 可能仍在启动。请查看日志：$stderr"
    } finally {
        $process.Dispose()
    }
} finally {
    $startupLock.Dispose()
}
