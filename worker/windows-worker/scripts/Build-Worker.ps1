param(
    [Parameter(Mandatory=$true)][string]$Wheelhouse,
    [Parameter(Mandatory=$true)][string]$OutputDirectory,
    [string]$Python = 'python'
)
$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
$wheels = (Resolve-Path -LiteralPath $Wheelhouse).Path
$bundle = Join-Path $OutputDirectory 'windows-worker'
if (Test-Path -LiteralPath $bundle) { throw 'Use an empty output location.' }
New-Item -ItemType Directory -Path $bundle | Out-Null
$target = Join-Path $bundle 'wheels'
New-Item -ItemType Directory -Path $target | Out-Null
$source = Join-Path $OutputDirectory ('build-worker-' + [Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $source | Out-Null
Copy-Item -LiteralPath (Join-Path $project 'pyproject.toml') -Destination $source
Copy-Item -LiteralPath (Join-Path $project 'src') -Destination $source -Recurse
& $Python (Join-Path $PSScriptRoot 'stage_search.py') $wheels $source $target
if ($LASTEXITCODE -ne 0) { throw 'Search dependency staging failed.' }
& $Python -m pip wheel --no-cache-dir --no-index --no-build-isolation --find-links $wheels --wheel-dir $target $source
if ($LASTEXITCODE -ne 0) { throw 'Offline Worker wheel build failed.' }
$buildScripts = 'Install-Worker.ps1', 'Uninstall-Worker.ps1', 'Upgrade-Worker.ps1', 'Start-Worker.ps1', 'Worker.ps1'
foreach ($name in $buildScripts) {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot $name) -Destination $bundle
}
Copy-Item -LiteralPath (Join-Path $project 'README.md') -Destination $bundle
Copy-Item -LiteralPath (Join-Path $project 'config.example.json') -Destination $bundle
Copy-Item -LiteralPath (Join-Path $project 'THIRD_PARTY_NOTICES.md') -Destination $bundle
Copy-Item -LiteralPath (Join-Path $project 'dsh-plugin') -Destination $bundle -Recurse
$files = Get-ChildItem -LiteralPath $target -File | Sort-Object Name
$files | ForEach-Object { '{0}  {1}' -f ((Get-FileHash -LiteralPath $_.FullName).Hash.ToLower()), ('wheels/' + $_.Name) } |
    Set-Content -LiteralPath (Join-Path $bundle 'SHA256SUMS.txt') -Encoding ascii
Compress-Archive -LiteralPath $bundle -DestinationPath (Join-Path $OutputDirectory 'Fat-Fish-Windows-Worker-x64.zip')
