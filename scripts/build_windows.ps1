[CmdletBinding()]
param(
    [string]$PythonExe = $env:VINPUT_PYTHON,
    [string]$NpmExe = "npm.cmd",
    [string]$DistDir = "",
    [switch]$NoBuildIsolation
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if (-not $DistDir) {
    $DistDir = Join-Path $RepoRoot "dist"
}

function Test-Python([string]$Exe) {
    if (-not $Exe) { return $false }
    try {
        & $Exe -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" 2>$null | Out-Null
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    }
}

if (-not (Test-Python $PythonExe)) {
    $PythonExe = ""
    $candidates = @()
    if ($env:VINPUT_PYTHON) { $candidates += $env:VINPUT_PYTHON }
    foreach ($name in @("python", "python3", "py")) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if ($cmd) { $candidates += $cmd.Source }
    }
    foreach ($candidate in $candidates) {
        if (Test-Python $candidate) {
            $PythonExe = $candidate
            break
        }
    }
}

if (-not $PythonExe) {
    throw "No Python >= 3.10 found. Pass -PythonExe <path> or set VINPUT_PYTHON."
}

$npmCmd = Get-Command $NpmExe -ErrorAction SilentlyContinue
if (-not $npmCmd) {
    throw "npm not found ('$NpmExe'). Install Node.js or pass -NpmExe <path>."
}

Write-Host "[build] Python: $PythonExe"
Write-Host "[build] npm: $($npmCmd.Source)"
New-Item -ItemType Directory -Force -Path $DistDir | Out-Null

Write-Host "[build] Checking Python syntax..."
$pyFiles = Get-ChildItem -Path $RepoRoot -Recurse -Filter "*.py" |
    Where-Object { $_.FullName -notmatch "\\__pycache__\\|\\.venv\\|\\venv\\" } |
    ForEach-Object { $_.FullName }
$syntaxCheck = @'
import sys
for name in sys.argv[1:]:
    with open(name, 'rb') as handle:
        compile(handle.read(), name, 'exec')
'@
& $PythonExe -c $syntaxCheck @pyFiles
if ($LASTEXITCODE -ne 0) { throw "Python syntax check failed." }

if (Test-Path (Join-Path $RepoRoot "pyproject.toml")) {
    Write-Host "[build] Building Python wheel..."
    # Remove stale setuptools output so old bytecode/data cannot leak into the wheel.
    foreach ($stale in @("build", "vinput_agent.egg-info")) {
        $stalePath = Join-Path $RepoRoot $stale
        if (Test-Path -LiteralPath $stalePath) {
            Remove-Item -LiteralPath $stalePath -Recurse -Force
        }
    }
    Push-Location $RepoRoot
    try {
        $pipArgs = @("-m", "pip", "wheel", "--no-deps", "--wheel-dir", $DistDir)
        if ($NoBuildIsolation) { $pipArgs += "--no-build-isolation" }
        $pipArgs += $RepoRoot
        & $PythonExe @pipArgs
        if ($LASTEXITCODE -ne 0) { throw "Python package build failed." }
    } finally {
        Pop-Location
    }
} else {
    Write-Host "[build] pyproject.toml not found; skipping Python package."
}

$NodeDir = Join-Path $RepoRoot "sdk\node"
$nodePkg = Join-Path $NodeDir "package.json"
if (Test-Path $nodePkg) {
    $nodeCmd = Get-Command "node.exe" -ErrorAction SilentlyContinue
    if ($nodeCmd) {
        Write-Host "[build] Checking Node.js SDK syntax..."
        & $nodeCmd.Source --check (Join-Path $NodeDir "index.js")
        if ($LASTEXITCODE -ne 0) { throw "Node.js SDK syntax check failed." }
    }
    Write-Host "[build] Packing Node.js SDK..."
    Push-Location $NodeDir
    try {
        & $npmCmd.Source pack --pack-destination $DistDir
        if ($LASTEXITCODE -ne 0) { throw "Node.js package build failed." }
    } finally {
        Pop-Location
    }
} else {
    Write-Host "[build] sdk/node/package.json not found; skipping Node.js package."
}

Write-Host "[build] Artifacts in $DistDir"
Get-ChildItem -LiteralPath $DistDir | Select-Object Name, Length
Write-Host "[build] Build complete."
