# Build the Windows MSI installer.
#
# Usage (on Windows, elevated PowerShell):
#   powershell -ExecutionPolicy Bypass -File installer\windows\build_msi.ps1 [-Version 1.0.0]
# Output: installer\dist\vinput-agent-<version>.msi
#
# Requires the WiX Toolset v3 (heat.exe, candle.exe, light.exe) on PATH.
# The MSI installs to %ProgramFiles%\vinput-agent, registers the
# "vinput-agent" Windows service, and the service launcher writes the
# machine-code baseline on first start if baseline.json is missing.
param(
    [string]$Version = "1.0.0"
)
$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = (Resolve-Path (Join-Path $ScriptDir "..\..")).Path
$DistDir = Join-Path $RepoRoot "installer\dist"
$WorkDir = Join-Path $env:TEMP ("vinput-msi-" + [guid]::NewGuid().ToString("N"))
$StageDir = Join-Path $WorkDir "stage"

foreach ($tool in @("heat.exe", "candle.exe", "light.exe")) {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
        Write-Error "$tool not found on PATH. Install the WiX Toolset v3 first."
        exit 1
    }
}

New-Item -ItemType Directory -Force -Path $StageDir | Out-Null
New-Item -ItemType Directory -Force -Path $DistDir | Out-Null

Write-Host "[msi] Staging payload..."
$items = @("core", "behavior", "ocr", "rag", "macro", "security", "platform_iface",
           "entrypoints", "sdk", "scheduler", "platform", "installer")
foreach ($item in $items) {
    $src = Join-Path $RepoRoot $item
    if (Test-Path $src) {
        Copy-Item -Recurse -Force $src (Join-Path $StageDir $item)
    }
}
foreach ($file in @("vinput-agent", "vscreen_cli.py", "config.example.yaml", "README.md")) {
    $src = Join-Path $RepoRoot $file
    if (Test-Path $src) { Copy-Item -Force $src (Join-Path $StageDir $file) }
}
Get-ChildItem -Path $StageDir -Recurse -Directory -Filter "__pycache__" | Remove-Item -Recurse -Force
Get-ChildItem -Path $StageDir -Recurse -Directory -Filter ".venv" | Remove-Item -Recurse -Force

# Service launcher: initializes config.yaml + baseline.json on first start, then runs the daemon.
$launcher = @'
@echo off
setlocal
set "INSTALL_DIR=%~dp0"
if not exist "%INSTALL_DIR%config.yaml" if exist "%INSTALL_DIR%config.example.yaml" copy /Y "%INSTALL_DIR%config.example.yaml" "%INSTALL_DIR%config.yaml" >nul
if not exist "%INSTALL_DIR%baseline.json" (
  python "%INSTALL_DIR%vscreen_cli.py" init-baseline "%INSTALL_DIR%baseline.json" >> "%INSTALL_DIR%install.log" 2>&1
)
python "%INSTALL_DIR%vinput-agent" --config "%INSTALL_DIR%config.yaml" daemon >> "%INSTALL_DIR%daemon.log" 2>&1
'@
Set-Content -Path (Join-Path $StageDir "vinput-agent-service.cmd") -Value $launcher -Encoding ASCII

Write-Host "[msi] Harvesting files with heat.exe..."
$appFiles = Join-Path $WorkDir "AppFiles.wxs"
& heat.exe dir $StageDir -cg AppFiles -dr INSTALLDIR -srd -sreg -scom -gg -sfrag -out $appFiles
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "[msi] Compiling with candle.exe..."
$wxs = Join-Path $ScriptDir "vinput-agent.wxs"
& candle.exe -nologo -arch x64 "-dVersion=$Version" "-dStageDir=$StageDir" -out (Join-Path $WorkDir "product.wixobj") $wxs
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
& candle.exe -nologo -arch x64 -out (Join-Path $WorkDir "AppFiles.wixobj") $appFiles
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "[msi] Linking with light.exe..."
$outMsi = Join-Path $DistDir ("vinput-agent-" + $Version + ".msi")
& light.exe -nologo -ext WixUIExtension -out $outMsi (Join-Path $WorkDir "product.wixobj") (Join-Path $WorkDir "AppFiles.wixobj")
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Remove-Item -Recurse -Force $WorkDir
Write-Host "[msi] Built $outMsi"
Write-Host "[msi] Install with the self-deleting wrapper: powershell -ExecutionPolicy Bypass -File installer\windows\install.ps1 $outMsi"
