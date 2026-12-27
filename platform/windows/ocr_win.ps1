param([Parameter(Mandatory = $true)][string]$Path)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and
    $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

function Await($WinRtTask, $ResultType) {
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    $netTask.Result
}

[void][Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
[void][Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
[void][Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]

$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($Path)) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])

$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($null -eq $engine) {
    $langs = [Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages
    if ($langs.Count -gt 0) {
        $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($langs[0])
    }
}
if ($null -eq $engine) {
    throw 'No Windows OCR recognizer language is installed'
}

$result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
$lines = @()
foreach ($line in $result.Lines) {
    $x1 = $null
    $y1 = $null
    $x2 = $null
    $y2 = $null
    foreach ($word in $line.Words) {
        $r = $word.BoundingRect
        if ($null -eq $x1 -or $r.X -lt $x1) { $x1 = $r.X }
        if ($null -eq $y1 -or $r.Y -lt $y1) { $y1 = $r.Y }
        if ($null -eq $x2 -or ($r.X + $r.Width) -gt $x2) { $x2 = $r.X + $r.Width }
        if ($null -eq $y2 -or ($r.Y + $r.Height) -gt $y2) { $y2 = $r.Y + $r.Height }
    }
    $box = @()
    if ($null -ne $x1) {
        $box = @([double]$x1, [double]$y1, [double]($x2 - $x1), [double]($y2 - $y1))
    }
    $lines += [pscustomobject]@{
        text = $line.Text
        confidence = 0.85
        box = $box
    }
}

[pscustomobject]@{
    ok = $true
    engine = 'windows_media_ocr'
    text = $result.Text
    confidence = 0.85
    lines = $lines
} | ConvertTo-Json -Depth 5 -Compress
