param([Parameter(Mandatory=$true)][string]$ImagePath)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Runtime.WindowsRuntime

$fileType = [Windows.Storage.StorageFile,Windows.Storage,ContentType=WindowsRuntime]
$streamType = [Windows.Storage.Streams.IRandomAccessStreamWithContentType,Windows.Storage.Streams,ContentType=WindowsRuntime]
$decoderType = [Windows.Graphics.Imaging.BitmapDecoder,Windows.Graphics.Imaging,ContentType=WindowsRuntime]
$bitmapType = [Windows.Graphics.Imaging.SoftwareBitmap,Windows.Graphics.Imaging,ContentType=WindowsRuntime]
$resultType = [Windows.Media.Ocr.OcrResult,Windows.Foundation,ContentType=WindowsRuntime]
$engine = [Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime]::TryCreateFromUserProfileLanguages()
if ($null -eq $engine) { exit 2 }

$convert = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.IsGenericMethod -and $_.GetParameters().Length -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
} | Select-Object -First 1
function Read-Operation($Operation, [Type]$Type) {
    return $convert.MakeGenericMethod($Type).Invoke($null, @($Operation)).GetAwaiter().GetResult()
}

$file = Read-Operation ($fileType::GetFileFromPathAsync($ImagePath)) $fileType
$stream = Read-Operation ($file.OpenReadAsync()) $streamType
try {
    $decoder = Read-Operation ($decoderType::CreateAsync($stream)) $decoderType
    $bitmap = Read-Operation ($decoder.GetSoftwareBitmapAsync()) $bitmapType
    try {
        $result = Read-Operation ($engine.RecognizeAsync($bitmap)) $resultType
        # Put the body ahead of title bars, toolbars and the status strip.
        $ordered = $result.Lines | Sort-Object @{Expression={
            $top = $_.Words[0].BoundingRect.Y
            if ($top -lt ($bitmap.PixelHeight * 0.12) -or $top -gt ($bitmap.PixelHeight * 0.95)) { 1 } else { 0 }
        }}, @{Expression={ $_.Words[0].BoundingRect.Y }}
        $lines = @($ordered | Select-Object -First 12 | ForEach-Object {
            $_.Text.Substring(0, [Math]::Min($_.Text.Length, 120))
        })
        ConvertTo-Json -InputObject $lines -Compress
    } finally { $bitmap.Dispose() }
} finally { $stream.Dispose() }
