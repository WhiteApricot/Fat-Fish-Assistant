param([string]$InstallDirectory = $PSScriptRoot)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath $InstallDirectory).Path
$marker = Join-Path $root '.fat-fish-worker-install'
if (!(Test-Path -LiteralPath $marker -PathType Leaf) -or
    (Get-Content -LiteralPath $marker -TotalCount 1) -cne 'FatFishWorkerInstall/v1' -or
    ((Get-Item -LiteralPath $root).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
    throw '无法确认这是 Worker 的安装目录，请检查 -InstallDirectory。'
}
$app = Join-Path $root 'venv'
if (Test-Path -LiteralPath $app) {
    $resolved = (Resolve-Path -LiteralPath $app).Path
    if ((Split-Path -Parent $resolved) -ine $root -or (Split-Path -Leaf $resolved) -ine 'venv' -or
        ((Get-Item -LiteralPath $resolved).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw '无法确认 Worker 的 Python 环境位于指定安装目录中，卸载已停止。'
    }
    Remove-Item -LiteralPath $resolved -Recurse
}
Write-Output 'Worker 程序已卸载，本机任务数据可继续归档。'
