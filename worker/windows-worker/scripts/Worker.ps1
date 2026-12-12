$ErrorActionPreference = 'Stop'
$interpreter = Join-Path $PSScriptRoot 'venv/Scripts/python.exe'
if (!(Test-Path -LiteralPath $interpreter -PathType Leaf)) {
    [Console]::Error.WriteLine('Worker 的 Python 环境尚未安装。请先安装 Windows Worker。')
    exit 1
}
$previousEncoding = [Console]::OutputEncoding
try {
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    & $interpreter -X utf8 -m fat_fish_worker @args
    $workerExit = $LASTEXITCODE
} finally {
    [Console]::OutputEncoding = $previousEncoding
}
exit $workerExit
