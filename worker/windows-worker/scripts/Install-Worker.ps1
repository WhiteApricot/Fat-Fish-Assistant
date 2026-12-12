param(
    [string]$InstallDirectory = (Join-Path $env:LOCALAPPDATA 'FatFishWorker'),
    [string]$Python = 'python',
    [string]$Wheelhouse = (Join-Path $PSScriptRoot 'wheels')
)
$ErrorActionPreference = 'Stop'
if (Test-Path -LiteralPath (Join-Path $InstallDirectory 'venv')) { throw '此目录已有 Python 环境，请选择新的安装目录。' }
& $Python -c 'import sys,struct; sys.exit(0 if sys.version_info[:2] == (3,12) and struct.calcsize("P") == 8 else 1)'
if ($LASTEXITCODE -ne 0) { throw '安装需要 64 位 Python 3.12，请通过 -Python 指定可用的解释器。' }
$wheels = (Resolve-Path -LiteralPath $Wheelhouse).Path
$manifest = Join-Path $PSScriptRoot 'SHA256SUMS.txt'
if (!(Test-Path -LiteralPath $manifest -PathType Leaf)) { throw '安装包缺少 SHA256SUMS.txt 校验清单，请重新获取完整安装包。' }
$remaining = [System.Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
Get-ChildItem -LiteralPath $wheels -File -Filter '*.whl' | ForEach-Object { [void]$remaining.Add($_.Name) }
foreach ($line in (Get-Content -LiteralPath $manifest)) {
    if ($line -notmatch '^([a-f0-9]{64})  wheels/([A-Za-z0-9_.+-]+\.whl)$') { throw '安装包的 SHA256SUMS.txt 校验清单格式有误。' }
    $digest, $name = $Matches[1], $Matches[2]
    if (!$remaining.Remove($name) -or (Get-FileHash -LiteralPath (Join-Path $wheels $name)).Hash -ine $digest) {
        throw "Python 安装依赖 $name 缺失或未通过校验，请重新获取完整安装包。"
    }
}
if ($remaining.Count) { throw '安装包包含未列入校验清单的 Python 安装依赖，请重新获取完整安装包。' }
New-Item -ItemType Directory -Path $InstallDirectory -Force | Out-Null
& $Python -m venv (Join-Path $InstallDirectory 'venv')
if ($LASTEXITCODE -ne 0) { throw '无法创建 Worker 的 Python 环境，请查看上方的错误详情。' }
$installed = Join-Path $InstallDirectory 'venv/Scripts/python.exe'
$packages = @('fat-fish-windows-worker')
$pdf = Join-Path $wheels 'pypdf-6.4.2-py3-none-any.whl'
if (Test-Path -LiteralPath $pdf -PathType Leaf) { $packages += $pdf }
& $installed -m pip install --no-index --find-links $wheels @packages
if ($LASTEXITCODE -ne 0) { throw 'Worker 离线安装失败，请查看上方的错误详情。' }
foreach ($name in ('Start-Worker.ps1', 'Worker.ps1', 'Uninstall-Worker.ps1')) {
    $source = Join-Path $PSScriptRoot $name
    if ((Split-Path -Parent ([IO.Path]::GetFullPath($source))) -ine ([IO.Path]::GetFullPath($InstallDirectory))) {
        Copy-Item -LiteralPath $source -Destination $InstallDirectory
    }
}
Set-Content -LiteralPath (Join-Path $InstallDirectory '.fat-fish-worker-install') -Value 'FatFishWorkerInstall/v1' -Encoding ascii
Write-Output "Worker 已安装到 $InstallDirectory"
