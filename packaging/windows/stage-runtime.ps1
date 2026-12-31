<#
.SYNOPSIS
  Prepare the Windows runtime for VirtualLive: Python 3.11.18 (python-build-
  standalone 20261215, install_only) + pinned pip dependencies + rvc-client.exe.

.DESCRIPTION
  Creates <RuntimeDir>\python (the standalone Python distribution) and
  <RuntimeDir>\bin\rvc-client.exe.  Run this once before packaging\windows\build.ps1.

  Install order (important — the onnxruntime/opencv overrides rely on it):
    1. pip install -r packaging\requirements\win.txt        (base.txt + onnxruntime-directml + opencv-python-headless)
    2. pip install --ignore-requires-python -r packaging\requirements\colab.txt
       (google-colab-cli 0.8.1 metadata says Python >= 3.12; pure-Python code runs on 3.11)
    3. pip install --no-deps insightface==2.2                (avoid its opencv-python + onnxruntime deps)
    4. pip uninstall -y onnxruntime                         (plain CPU ORT must not shadow DirectML)
    5. build voice\rvc-client-rs with cargo (optional but recommended)

  Everything is downloaded from PyPI / GitHub at build time; nothing is
  committed.  The runtime is ~1.2–1.6 GB unpacked.

.PARAMETER RuntimeDir
  Output runtime directory. Default: <repo>\runtime.

.PARAMETER Force
  Recreate the Python runtime from the downloaded archive even if it exists.

.PARAMETER PythonUrl
  Override the python-build-standalone archive URL.

.PARAMETER SkipPip
  Only fetch/extract Python and build rvc-client (no pip install).

.PARAMETER SkipRvcClient
  Skip building the Rust rvc-client.

.EXAMPLE
  pwsh -File packaging\windows\stage-runtime.ps1
  pwsh -File packaging\windows\stage-runtime.ps1 -Force
#>
[CmdletBinding()]
param(
    [string]$RuntimeDir = "",
    [switch]$Force,
    [string]$PythonUrl = "https://github.com/astral-sh/python-build-standalone/releases/download/20261215/cpython-3.11.18%2B20261215-x86_64-pc-windows-msvc-install_only.tar.gz",
    [switch]$SkipPip,
    [switch]$SkipRvcClient
)

$ErrorActionPreference = "Stop"
$Repo = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$Req = Join-Path $Repo "packaging\requirements"
if (-not $RuntimeDir) { $RuntimeDir = Join-Path $Repo "runtime" }
$RuntimeDir = [System.IO.Path]::GetFullPath($RuntimeDir)
$PyDir = Join-Path $RuntimeDir "python"
$BinDir = Join-Path $RuntimeDir "bin"
$PyExe = Join-Path $PyDir "python.exe"

function Write-Step([string]$msg) { Write-Host "==> $msg" -ForegroundColor Cyan }
function Fail([string]$msg) { Write-Host "ERROR: $msg" -ForegroundColor Red; exit 1 }

Write-Step "Repo      : $Repo"
Write-Step "RuntimeDir: $RuntimeDir"

New-Item -ItemType Directory -Force -Path $RuntimeDir, $BinDir | Out-Null

# ---------------------------------------------------------------------------
# 1. Standalone Python 3.11.18 (python-build-standalone install_only)
# ---------------------------------------------------------------------------
if ($Force -and (Test-Path $PyDir)) {
    Write-Step "Removing existing python runtime"
    Remove-Item -Recurse -Force $PyDir
}
if (-not (Test-Path $PyExe)) {
    $tar = Join-Path $RuntimeDir "cpython-3.11.18-install_only.tar.gz"
    if (-not (Test-Path $tar)) {
        Write-Step "Downloading Python 3.11.18 runtime (python-build-standalone 20261215)"
        $old = $ProgressPreference
        $ProgressPreference = "SilentlyContinue"
        try {
            Invoke-WebRequest -Uri $PythonUrl -OutFile $tar -UseBasicParsing -TimeoutSec 600
        } finally { $ProgressPreference = $old }
    }
    $tarSize = (Get-Item $tar).Length
    if ($tarSize -lt 10MB) { Fail "Downloaded Python archive looks too small ($tarSize bytes): $tar" }
    Write-Step ("Extracting {0:N0} MB ..." -f ($tarSize / 1MB))
    $tmp = Join-Path $RuntimeDir "_pbs_extract"
    if (Test-Path $tmp) { Remove-Item -Recurse -Force $tmp }
    New-Item -ItemType Directory -Force -Path $tmp | Out-Null
    & tar.exe -xzf $tar -C $tmp
    if ($LASTEXITCODE -ne 0) { Fail "tar.exe failed to extract $tar" }
    # archive contains a top-level "python/" directory
    $srcPy = Join-Path $tmp "python"
    if (-not (Test-Path (Join-Path $srcPy "python.exe"))) { Fail "Unexpected archive layout: $srcPy\python.exe not found" }
    if (Test-Path $PyDir) { Remove-Item -Recurse -Force $PyDir }
    Move-Item -LiteralPath $srcPy -Destination $PyDir
    Remove-Item -Recurse -Force $tmp
    Remove-Item -Force $tar -ErrorAction SilentlyContinue
} else {
    Write-Step "Python runtime already present: $PyDir (use -Force to recreate)"
}
if (-not (Test-Path (Join-Path $PyDir "pythonw.exe"))) { Fail "pythonw.exe missing in $PyDir" }
$pyver = & $PyExe -c "import sys; print(sys.version.split()[0])"
Write-Step "Python: $pyver ($PyExe)"
if ($pyver -notlike "3.11.*") { Fail "Expected Python 3.11.x, got $pyver" }

# ---------------------------------------------------------------------------
# 2. Dependencies
# ---------------------------------------------------------------------------
if (-not $SkipPip) {
    $env:PYTHONNOUSERSITE = "1"
    $pipCommon = @("-m", "pip", "install", "--disable-pip-version-check", "--no-warn-script-location", "--progress-bar", "off", "--timeout", "60", "--retries", "3")

    Write-Step "pip: base.txt + win.txt (customtkinter, Pillow, numpy, scipy, audio, onnxruntime-directml, opencv-headless, ...)"
    & $PyExe @pipCommon -r (Join-Path $Req "win.txt")
    if ($LASTEXITCODE -ne 0) { Fail "pip install win.txt failed ($LASTEXITCODE)" }

    Write-Step "pip: colab.txt (google-colab-cli 0.8.1; --ignore-requires-python because metadata says >=3.12)"
    & $PyExe @pipCommon --ignore-requires-python -r (Join-Path $Req "colab.txt")
    if ($LASTEXITCODE -ne 0) { Fail "pip install colab.txt failed ($LASTEXITCODE)" }

    Write-Step "pip: insightface==2.2 (--no-deps; opencv/onnxruntime already pinned)"
    & $PyExe @pipCommon --no-deps "insightface==2.2"
    if ($LASTEXITCODE -ne 0) { Fail "pip install insightface failed ($LASTEXITCODE)" }

    Write-Step "pip: ensure plain onnxruntime is NOT installed (must not shadow DirectML)"
    & $PyExe -m pip uninstall -y onnxruntime 2>&1 | Out-Null
    & $PyExe @pipCommon --force-reinstall --no-deps "onnxruntime-directml==1.24.4"
    if ($LASTEXITCODE -ne 0) { Fail "force-reinstall onnxruntime-directml failed ($LASTEXITCODE)" }

    Write-Step "Verifying runtime imports"
    $check = & $PyExe -c "import customtkinter, PIL, numpy, scipy, sounddevice, soundfile, requests, insightface, cv2, imageio_ffmpeg, pyvirtualcam, cv2_enumerate_cameras, onnx, skimage, tqdm, keyring, keyrings.alt, google_auth_oauthlib, colab_cli, colab_cli.cli; import onnxruntime as ort; assert 'DmlExecutionProvider' in ort.get_available_providers(); print('IMPORTS_OK')" 2>&1
    if ($LASTEXITCODE -ne 0 -or ($check -join "`n") -notmatch "IMPORTS_OK") {
        Write-Host ($check -join "`n")
        Fail "Runtime import verification failed"
    }
    Write-Step "Runtime imports OK (onnxruntime DirectML providers present)"
} else {
    Write-Warning "Skipping pip install (-SkipPip)"
}

# ---------------------------------------------------------------------------
# 3. rvc-client.exe (Rust; mic -> RVC server -> virtual cable)
# ---------------------------------------------------------------------------
$rvcSrc = Join-Path $Repo "voice\rvc-client-rs"
$rvcDst = Join-Path $BinDir "rvc-client.exe"
if (-not $SkipRvcClient) {
    $cargo = Get-Command cargo -ErrorAction SilentlyContinue
    if (-not $cargo) {
        $cand = Join-Path $env:USERPROFILE ".cargo\bin\cargo.exe"
        if (Test-Path $cand) { $cargo = Get-Item $cand }
    }
    if (-not $cargo) {
        Write-Warning "cargo not found — skipping rvc-client build (the app falls back to the Python client)"
    } elseif (-not (Test-Path (Join-Path $rvcSrc "Cargo.toml"))) {
        Write-Warning "voice\rvc-client-rs not found — skipping rvc-client build"
    } else {
        Write-Step "Building rvc-client (cargo build --release in voice\rvc-client-rs)"
        Push-Location $rvcSrc
        try {
            & $cargo.Source build --release
            if ($LASTEXITCODE -ne 0) { Fail "cargo build rvc-client failed ($LASTEXITCODE)" }
        } finally { Pop-Location }
        $built = Join-Path $rvcSrc "target\release\rvc-client.exe"
        if (-not (Test-Path $built)) { Fail "rvc-client.exe not found after build: $built" }
        Copy-Item -LiteralPath $built -Destination $rvcDst -Force
        Write-Step ("rvc-client.exe -> {0} ({1:N0} KB)" -f $rvcDst, ((Get-Item $rvcDst).Length / 1KB))
    }
} else {
    Write-Warning "Skipping rvc-client build (-SkipRvcClient)"
}

# ---------------------------------------------------------------------------
# 4. Summary
# ---------------------------------------------------------------------------
$size = (Get-ChildItem -LiteralPath $RuntimeDir -Recurse -Force -File -ErrorAction SilentlyContinue | Measure-Object -Property Length -Sum).Sum
Write-Step ("Runtime ready: {0} ({1:N0} MB)" -f $RuntimeDir, ($size / 1MB))
Write-Step "Next: pwsh -File packaging\windows\build.ps1"
exit 0
