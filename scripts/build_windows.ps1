[CmdletBinding()]
param(
    [string]$PythonExe = $env:VINPUT_PYTHON,
    [string]$NpmExe = "npm.cmd",
    [string]$DistDir = "",
    [string]$AndroidSdk = "",
    [string]$JavaHome = "",
    [switch]$NoBuildIsolation,
    [switch]$SkipAndroid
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

function Resolve-JavaHome {
    param([string]$Requested)
    $candidates = @()
    if ($Requested) { $candidates += $Requested }
    $programFilesX86 = [Environment]::GetEnvironmentVariable("ProgramFiles(x86)")
    $programFiles = [Environment]::GetEnvironmentVariable("ProgramFiles")
    if ($programFilesX86) { $candidates += (Join-Path $programFilesX86 "Android_studio\jbr") }
    if ($programFiles) { $candidates += (Join-Path $programFiles "Android\Android Studio\jbr") }
    if ($env:LOCALAPPDATA) { $candidates += (Join-Path $env:LOCALAPPDATA "Programs\Android Studio\jbr") }
    if ($env:JAVA_HOME) { $candidates += $env:JAVA_HOME }
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path -LiteralPath (Join-Path $candidate "bin\java.exe"))) {
            return $candidate
        }
    }
    return $null
}

function Resolve-AndroidSdk {
    param([string]$Requested)
    $candidates = @()
    if ($Requested) { $candidates += $Requested }
    if ($env:ANDROID_HOME) { $candidates += $env:ANDROID_HOME }
    if ($env:ANDROID_SDK_ROOT) { $candidates += $env:ANDROID_SDK_ROOT }
    if ($env:LOCALAPPDATA) { $candidates += (Join-Path $env:LOCALAPPDATA "Android\Sdk") }
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path -LiteralPath $candidate)) {
            return $candidate
        }
    }
    return $null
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

$fetchScript = Join-Path $RepoRoot "scripts\fetch_ghost_hid.py"
if (-not (Test-Path -LiteralPath $fetchScript)) {
    throw "GhostHID fetch helper not found: $fetchScript"
}
$GhostHidSource = Join-Path $RepoRoot "build\ghost-hid-src"
Write-Host "[build] Fetching pinned GhostHID source from GitHub..."
& $PythonExe $fetchScript --dest $GhostHidSource
if ($LASTEXITCODE -ne 0) { throw "GhostHID source download/patch failed." }

if ($SkipAndroid) {
    Write-Host "[build] Skipping Android APK build (-SkipAndroid)."
} else {
    $resolvedJavaHome = Resolve-JavaHome -Requested $JavaHome
    if (-not $resolvedJavaHome) {
        throw "Java not found for Android build. Pass -JavaHome <jdk> or use -SkipAndroid."
    }
    $resolvedAndroidSdk = Resolve-AndroidSdk -Requested $AndroidSdk
    if (-not $resolvedAndroidSdk) {
        throw "Android SDK not found. Pass -AndroidSdk <sdk> or use -SkipAndroid."
    }
    $gradlew = Join-Path $GhostHidSource "gradlew.bat"
    if (-not (Test-Path -LiteralPath $gradlew)) {
        throw "GhostHID Gradle wrapper not found: $gradlew"
    }
    Write-Host "[build] Java: $resolvedJavaHome"
    Write-Host "[build] Android SDK: $resolvedAndroidSdk"
    Write-Host "[build] Building GhostHID debug APK..."
    $oldJavaHome = $env:JAVA_HOME
    $oldAndroidHome = $env:ANDROID_HOME
    $oldAndroidSdkRoot = $env:ANDROID_SDK_ROOT
    try {
        $env:JAVA_HOME = $resolvedJavaHome
        $env:ANDROID_HOME = $resolvedAndroidSdk
        $env:ANDROID_SDK_ROOT = $resolvedAndroidSdk
        Push-Location $GhostHidSource
        try {
            & $gradlew --no-daemon --console=plain :app:assembleDebug
            if ($LASTEXITCODE -ne 0) { throw "GhostHID Android build failed." }
        } finally {
            Pop-Location
        }
    } finally {
        if ($null -eq $oldJavaHome) { Remove-Item Env:JAVA_HOME -ErrorAction SilentlyContinue } else { $env:JAVA_HOME = $oldJavaHome }
        if ($null -eq $oldAndroidHome) { Remove-Item Env:ANDROID_HOME -ErrorAction SilentlyContinue } else { $env:ANDROID_HOME = $oldAndroidHome }
        if ($null -eq $oldAndroidSdkRoot) { Remove-Item Env:ANDROID_SDK_ROOT -ErrorAction SilentlyContinue } else { $env:ANDROID_SDK_ROOT = $oldAndroidSdkRoot }
    }
    $apk = Join-Path $GhostHidSource "app\build\outputs\apk\debug\app-debug.apk"
    if (-not (Test-Path -LiteralPath $apk)) {
        throw "GhostHID APK was not produced at $apk"
    }
    Copy-Item -LiteralPath $apk -Destination (Join-Path $DistDir "ghost-hid-debug.apk") -Force
    Write-Host "[build] GhostHID APK: $(Join-Path $DistDir 'ghost-hid-debug.apk')"
}

Write-Host "[build] Artifacts in $DistDir"
Get-ChildItem -LiteralPath $DistDir | Select-Object Name, Length
Write-Host "[build] Build complete."
