param(
    [Parameter(Mandatory=$true)][string]$CurrentDirectory,
    [Parameter(Mandatory=$true)][string]$NewDirectory,
    [string]$Python = 'python'
)
$ErrorActionPreference = 'Stop'
$current = (Resolve-Path -LiteralPath $CurrentDirectory).Path.TrimEnd('\')
$next = [IO.Path]::GetFullPath($NewDirectory).TrimEnd('\')
if (!(Test-Path -LiteralPath (Join-Path $current 'venv/Scripts/python.exe') -PathType Leaf)) {
    throw '在指定位置找不到当前的 Worker 安装，请检查 -CurrentDirectory。'
}
if ($next -ieq $current -or $next.StartsWith($current + '\', [StringComparison]::OrdinalIgnoreCase) -or
    $current.StartsWith($next + '\', [StringComparison]::OrdinalIgnoreCase) -or (Test-Path -LiteralPath $next)) {
    throw '请在当前 Worker 安装目录旁选择一个尚未创建的新目录。'
}
& (Join-Path $PSScriptRoot 'Install-Worker.ps1') -InstallDirectory $next -Python $Python
& (Join-Path $next 'venv/Scripts/python.exe') -m fat_fish_worker --help | Out-Null
if ($LASTEXITCODE -ne 0) { throw '新版 Worker 未通过启动检查，请查看上方的错误详情。' }
Write-Output '新版 Worker 已安装。请先停止正在运行的 Worker，再沿用原有配置文件和数据目录启动新版。'
