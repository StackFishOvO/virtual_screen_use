# Self-deleting Windows installer wrapper.
#
# Usage (elevated PowerShell):
#   powershell -ExecutionPolicy Bypass -File install.ps1 [path\to\vinput-agent-<version>.msi]
#
# Installs the MSI (payload -> %ProgramFiles%\vinput-agent, registers the
# "vinput-agent" service), then deletes the MSI and this script itself with
# Remove-Item $MyInvocation.MyCommand.Path.
#
# LIMITATION (README.md): a user can copy the installer before running it;
# self-deletion cannot prevent that.
param(
    [string]$MsiPath = ""
)
$ErrorActionPreference = "Stop"

$SelfPath = $MyInvocation.MyCommand.Path
$ScriptDir = Split-Path -Parent $SelfPath

if (-not $MsiPath) {
    $candidate = Get-ChildItem -Path $ScriptDir -Filter "vinput-agent-*.msi" -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if ($candidate) { $MsiPath = $candidate.FullName }
}
if (-not $MsiPath -or -not (Test-Path -LiteralPath $MsiPath)) {
    Write-Error "MSI not found. Build it first: powershell -ExecutionPolicy Bypass -File installer\windows\build_msi.ps1"
    exit 1
}

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Error "Administrator privileges are required to install the service."
    exit 1
}

Write-Host "[install] Installing $MsiPath ..."
$proc = Start-Process -FilePath "msiexec.exe" -ArgumentList @("/i", "`"$MsiPath`"", "/qn", "/norestart") -Wait -PassThru
if ($proc.ExitCode -ne 0) {
    Write-Error "msiexec failed with exit code $($proc.ExitCode)"
    exit $proc.ExitCode
}

Write-Host "[install] Installed to $env:ProgramFiles\vinput-agent; removing installer artifacts..."
Remove-Item -LiteralPath $MsiPath -Force -ErrorAction SilentlyContinue
Remove-Item -LiteralPath $SelfPath -Force -ErrorAction SilentlyContinue
Write-Host "[install] Done. Original installer path no longer exists: $MsiPath"
Write-Host "[install] The service starts in dry-run mode (config.yaml dry_run: true)."
