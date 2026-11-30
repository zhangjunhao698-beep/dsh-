param(
    [string]$PagesDir = 'D:\dsh_work_data\daily_caht\refs\_qcr\pages',
    [string]$OutDir   = 'D:\dsh_work_data\daily_caht\refs\_qcr\text'
)

$ErrorActionPreference = 'Stop'
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

function Await($WinRtTask, $ResultType) {
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    $netTask.Result
}

[Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType = WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime] | Out-Null
[Windows.Globalization.Language, Windows.Globalization, ContentType = WindowsRuntime] | Out-Null

$lang = New-Object Windows.Globalization.Language 'zh-Hans-CN'
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
if ($null -eq $engine) { throw 'OCR engine unavailable for zh-Hans-CN' }
Write-Output "engine: $($engine.RecognizerLanguage.LanguageTag)  maxDim=$($engine.MaxImageDimension)"

$files = Get-ChildItem -LiteralPath $PagesDir -Filter '*.png' | Sort-Object Name
$n = 0
foreach ($f in $files) {
    $target = Join-Path $OutDir ($f.BaseName + '.txt')
    if (Test-Path -LiteralPath $target) { $n++; continue }

    $file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($f.FullName)) ([Windows.Storage.StorageFile])
    $stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
    $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])

    $lines = foreach ($line in $result.Lines) { $line.Text }
    Set-Content -LiteralPath $target -Value ($lines -join "`n") -Encoding UTF8
    $stream.Dispose()

    $n++
    if ($n % 10 -eq 0) { Write-Output "ocr $n / $($files.Count)" }
}
Write-Output "done $n pages"
