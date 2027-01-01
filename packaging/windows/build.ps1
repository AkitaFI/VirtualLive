<#
.SYNOPSIS
  Build the Windows installer for VirtualLive (Inno Setup 6).

.DESCRIPTION
  Stages dist\win\VirtualLive from the repository + an existing runtime\
  (runtime\python\python.exe + runtime\bin\rvc-client.exe) + the Rust launcher
  (packaging\launcher-rs\target\release\VirtualLive.exe), then runs ISCC.

  The runtime can be created with packaging\windows\stage-runtime.ps1, or
  copied from a previous build.  This script never installs Python packages
  itself - it only stages files and compiles the installer.

  What is staged (from the repo root):
    app.py, vl\, voice\, faceswap\, assets\, docs\, README_RU.md, README.md,
    LICENSE, THIRD_PARTY.md, CHANGELOG.md, SECURITY.md, CONTRIBUTING.md
  Excluded from staging (never shipped):
    voice\pycolab, voice\accounts, voice\winaccounts, voice\voices\* (except
    voices.json), voice\rvc-client-rs\target*, voice\logs, voice\train_jobs,
    voice\voices_incoming, voice\settings.json, voice\voices\*.zip,
    faceswap\models, faceswap\logs, faceswap\outputs, faceswap\samples,
    faceswap\.venv, faceswap\_dlc_probe, cloud-pack, cache, logs, runtime
    (runtime is copied separately), dist, build, __pycache__, *.pyc, *.onnx,
    *.npy, *.pth, *.zip (except kept voice\voices\voices.json), *.wav.

.PARAMETER RuntimeDir
  Path to a prepared runtime dir (python\ + bin\rvc-client.exe).  Default:
  <repo>\runtime.  If it is missing this script FAILS unless -SkipRuntimeCheck.

.PARAMETER Iscc
  Path to ISCC.exe.  Auto-detected if omitted (PATH, common Inno Setup 6
  locations, and the Antigravity IDE bundled copy on this machine).

.PARAMETER SkipLauncherBuild
  Reuse packaging\launcher-rs\target\release\VirtualLive.exe if present.

.PARAMETER SkipIscc
  Only stage dist\win\VirtualLive (useful for inspection / CI artifacts).

.PARAMETER Clean
  Remove dist\win\VirtualLive before staging.

.EXAMPLE
  pwsh -File packaging\windows\build.ps1
  pwsh -File packaging\windows\build.ps1 -Clean
  pwsh -File packaging\windows\build.ps1 -RuntimeDir C:\build\rt -SkipLauncherBuild
#>
[CmdletBinding()]
param(
    [string]$RuntimeDir = "",
    [string]$Iscc = "",
    [switch]$SkipLauncherBuild,
    [switch]$SkipRuntimeCheck,
    [switch]$SkipIscc,
    [switch]$Clean
)

$ErrorActionPreference = "Stop"
$Repo = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$Dist = Join-Path $Repo "dist\win\VirtualLive"
$StageOut = Join-Path $Repo "dist"
$LauncherDir = Join-Path $Repo "packaging\launcher-rs"
$LauncherExe = Join-Path $LauncherDir "target\release\VirtualLive.exe"

function Write-Step([string]$msg) { Write-Host "==> $msg" -ForegroundColor Cyan }
function Fail([string]$msg) { Write-Host "ERROR: $msg" -ForegroundColor Red; exit 1 }

if (-not $RuntimeDir) { $RuntimeDir = Join-Path $Repo "runtime" }
$RuntimeDir = [System.IO.Path]::GetFullPath($RuntimeDir)

Write-Step "Repository: $Repo"
Write-Step "Stage dir : $Dist"

# ---------------------------------------------------------------------------
# 1. Launcher exe
# ---------------------------------------------------------------------------
if (-not $SkipLauncherBuild) {
    Write-Step "Building Rust launcher (cargo build --release)"
    $cargo = Get-Command cargo -ErrorAction SilentlyContinue
    if (-not $cargo) {
        $cand = Join-Path $env:USERPROFILE ".cargo\bin\cargo.exe"
        if (Test-Path $cand) { $cargo = Get-Item $cand } else { $cargo = $null }
    }
    if (-not $cargo) {
        if (Test-Path $LauncherExe) {
            Write-Warning "cargo not found; using existing launcher $LauncherExe"
        } else {
            Fail "cargo not found and $LauncherExe does not exist. Install Rust (https://rustup.rs) or pass -SkipLauncherBuild with a prebuilt exe."
        }
    } else {
        Push-Location $LauncherDir
        try {
            & $cargo.Source build --release
            if ($LASTEXITCODE -ne 0) { Fail "cargo build failed ($LASTEXITCODE)" }
        } finally { Pop-Location }
    }
}
if (-not (Test-Path $LauncherExe)) { Fail "Launcher exe not found: $LauncherExe" }
Write-Step "Launcher: $LauncherExe ($([math]::Round((Get-Item $LauncherExe).Length/1KB)) KB)"

# ---------------------------------------------------------------------------
# 2. Runtime sanity check
# ---------------------------------------------------------------------------
$RuntimePy = Join-Path $RuntimeDir "python\python.exe"
$RuntimePyw = Join-Path $RuntimeDir "python\pythonw.exe"
$RvcClient = Join-Path $RuntimeDir "bin\rvc-client.exe"
if (-not $SkipRuntimeCheck) {
    if (-not (Test-Path $RuntimePy)) { Fail "Runtime python not found: $RuntimePy. Run packaging\windows\stage-runtime.ps1 first (or pass -SkipRuntimeCheck for a layout-only test build)." }
    if (-not (Test-Path $RuntimePyw)) { Fail "Runtime pythonw.exe not found: $RuntimePyw" }
    if (-not (Test-Path $RvcClient)) {
        Write-Warning "runtime\bin\rvc-client.exe not found - the app will fall back to the Python RVC client. Build it with: cargo build --release in voice\rvc-client-rs and copy to runtime\bin\rvc-client.exe"
    }
    $pyver = & $RuntimePy -c "import sys; print(sys.version.split()[0])" 2>$null
    Write-Step "Runtime Python: $pyver"
    $hasColab = & $RuntimePy -c "import colab_cli, keyring, keyrings.alt, insightface, onnxruntime, cv2, customtkinter; print('ok')" 2>$null
    if ($hasColab -ne "ok") {
        Write-Warning "Runtime dependency import check failed (expected for a partial runtime). Package the runtime with stage-runtime.ps1 for a release build."
    } else {
        Write-Step "Runtime imports: colab_cli/keyring/insightface/onnxruntime/cv2/customtkinter OK"
    }
} else {
    Write-Warning "Skipping runtime checks (-SkipRuntimeCheck)"
}

# ---------------------------------------------------------------------------
# 3. Stage application files
# ---------------------------------------------------------------------------
if ($Clean -and (Test-Path $Dist)) {
    Write-Step "Cleaning $Dist"
    Remove-Item -Recurse -Force $Dist
}
New-Item -ItemType Directory -Force -Path $Dist | Out-Null

function Copy-Tree {
    param([string]$Src, [string]$Dst, [string[]]$ExcludeDirs = @(), [string[]]$ExcludeFiles = @())
    $Src = [System.IO.Path]::GetFullPath($Src)
    if (-not (Test-Path $Src)) { return }
    $Dst = [System.IO.Path]::GetFullPath($Dst)
    Get-ChildItem -LiteralPath $Src -Recurse -Force | ForEach-Object {
        $rel = $_.FullName.Substring($Src.Length).TrimStart('\')
        $parts = $rel -split '\\'
        foreach ($ex in $ExcludeDirs) {
            if ($parts -contains $ex) { return }
        }
        foreach ($pat in $ExcludeFiles) {
            if ($_.Name -like $pat) { return }
        }
        $target = Join-Path $Dst $rel
        if ($_.PSIsContainer) {
            New-Item -ItemType Directory -Force -Path $target | Out-Null
        } else {
            $tdir = Split-Path -Parent $target
            if (-not (Test-Path $tdir)) { New-Item -ItemType Directory -Force -Path $tdir | Out-Null }
            Copy-Item -LiteralPath $_.FullName -Destination $target -Force
        }
    }
}

Write-Step "Staging application files"

# app.py + top-level docs
foreach ($f in "app.py", "README_RU.md", "README.md", "LICENSE", "NOTICE.md", "PRIVACY.md", "THIRD_PARTY.md", "CHANGELOG.md", "SECURITY.md", "CONTRIBUTING.md") {
    $src = Join-Path $Repo $f
    if (Test-Path $src) { Copy-Item -LiteralPath $src -Destination (Join-Path $Dist $f) -Force }
    else { Write-Warning "Missing top-level file: $f" }
}

# vl/ - shippable Python package (no caches)
Copy-Tree -Src (Join-Path $Repo "vl") -Dst (Join-Path $Dist "vl") -ExcludeDirs @("__pycache__") -ExcludeFiles @("*.pyc", "*.pyo", "*.log")

# mcp/ - stdio MCP server (AI speaks through VirtualLive voices) + docs
if (Test-Path (Join-Path $Repo "mcp")) {
    Copy-Tree -Src (Join-Path $Repo "mcp") -Dst (Join-Path $Dist "mcp") -ExcludeDirs @("__pycache__", "out") -ExcludeFiles @("*.pyc", "*.pyo", "*.log", "*.wav", "*.mp3")
}

# assets/ + docs/ (docs: everything except DEV_SPEC.md? keep DEV_SPEC too - it is public architecture doc)
Copy-Tree -Src (Join-Path $Repo "assets") -Dst (Join-Path $Dist "assets") -ExcludeFiles @("*.psd", "*.xcf")
Copy-Tree -Src (Join-Path $Repo "docs") -Dst (Join-Path $Dist "docs") -ExcludeDirs @("__pycache__")

# voice/ - engine + UI + rvc-client-rs source (for GPL compliance / debugging),
# but no accounts, no installed voices (only voices.json), no models, no logs.
$voiceExcludeDirs = @("pycolab", "accounts", "winaccounts", "target", "logs", "train_jobs", "voices_incoming", "__pycache__", "node_modules", ".venv", "venv")
$voiceExcludeFiles = @("*.pyc", "*.pyo", "*.log", "*.onnx", "*.npy", "*.wav", "*.mp3", "*.zip", "*.pth", "*.pt", "*.ckpt", "*.exe", "settings.json", "cloudflared*")
Copy-Tree -Src (Join-Path $Repo "voice") -Dst (Join-Path $Dist "voice") -ExcludeDirs $voiceExcludeDirs -ExcludeFiles $voiceExcludeFiles
# voices registry only (empty default registry, tracked in git)
$voicesDir = Join-Path $Dist "voice\voices"
if (Test-Path $voicesDir) { Remove-Item -LiteralPath $voicesDir -Recurse -Force }
New-Item -ItemType Directory -Force -Path $voicesDir | Out-Null
if (Test-Path (Join-Path $Repo "voice\voices\voices.json")) {
    Copy-Item -LiteralPath (Join-Path $Repo "voice\voices\voices.json") -Destination (Join-Path $voicesDir "voices.json") -Force
} else {
    '{"default": "", "voices": []}' | Set-Content -Encoding utf8 (Join-Path $voicesDir "voices.json")
}
# Force the published registry to be empty: a developer's local voice list
# (ids, names, epochs) must never leak into a release build.
if (Test-Path (Join-Path $voicesDir "voices.json")) {
    '{"default": "", "voices": []}' | Set-Content -Encoding utf8 (Join-Path $voicesDir "voices.json")
}
# voice tools/login helper are included; train/ reference notebooks are included (text)

# faceswap/ - engine + UI, no models, no outputs/logs/samples, no venv/target.
$fsExcludeDirs = @("models", "logs", "outputs", "samples", ".venv", "venv", "_dlc_probe", "target", "__pycache__", "node_modules")
$fsExcludeFiles = @("*.pyc", "*.pyo", "*.log", "*.onnx", "*.zip", "*.mp4", "*.wav", "*.jpg", "*.jpeg", "*.png", "*.pth", "*.pt")
# Keep the app icons (faceswap.ico / faceswap_icon.png) - they are UI assets.
Copy-Tree -Src (Join-Path $Repo "faceswap") -Dst (Join-Path $Dist "faceswap") -ExcludeDirs $fsExcludeDirs -ExcludeFiles ($fsExcludeFiles | Where-Object { $_ -notin @("*.png") })
foreach ($keep in "faceswap.ico", "faceswap_icon.png") {
    $src = Join-Path $Repo "faceswap\$keep"
    if (Test-Path $src) { Copy-Item -LiteralPath $src -Destination (Join-Path $Dist "faceswap\$keep") -Force }
}

# empty data dirs (the installer also creates them; useful for manual dist runs)
foreach ($d in "voice\voices", "voice\accounts", "faceswap\models", "faceswap\logs", "faceswap\outputs", "cloud-pack\voice", "cache", "logs") {
    New-Item -ItemType Directory -Force -Path (Join-Path $Dist $d) | Out-Null
}

# launcher exe at the app root
Copy-Item -LiteralPath $LauncherExe -Destination (Join-Path $Dist "VirtualLive.exe") -Force

# ---------------------------------------------------------------------------
# 4. Copy runtime (python + rvc-client)
# ---------------------------------------------------------------------------
if (Test-Path (Join-Path $RuntimeDir "python")) {
    Write-Step "Copying runtime from $RuntimeDir (this can take a minute)"
    $rtDst = Join-Path $Dist "runtime"
    if (Test-Path $rtDst) { Remove-Item -Recurse -Force $rtDst }
    New-Item -ItemType Directory -Force -Path $rtDst | Out-Null
    Copy-Item -LiteralPath (Join-Path $RuntimeDir "python") -Destination (Join-Path $rtDst "python") -Recurse -Force
    $rtBinSrc = Join-Path $RuntimeDir "bin"
    if (Test-Path $rtBinSrc) {
        Copy-Item -LiteralPath $rtBinSrc -Destination (Join-Path $rtDst "bin") -Recurse -Force
    } else {
        New-Item -ItemType Directory -Force -Path (Join-Path $rtDst "bin") | Out-Null
    }
    # trim junk from the copied python
    Get-ChildItem -LiteralPath (Join-Path $rtDst "python") -Recurse -Force -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue |
        Where-Object { $_.FullName -notmatch '\\Lib\\site-packages\\' } | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
    foreach ($junk in "python.pdb", "pythonw.pdb", "python3.pdb", "python311.pdb") {
        $p = Join-Path $rtDst "python\$junk"
        if (Test-Path $p) { Remove-Item -Force $p -ErrorAction SilentlyContinue }
    }
    # rvc-client.exe (peer of python/)
    if (Test-Path (Join-Path $RuntimeDir "bin\rvc-client.exe")) {
        Copy-Item -LiteralPath (Join-Path $RuntimeDir "bin\rvc-client.exe") -Destination (Join-Path $rtDst "bin\rvc-client.exe") -Force
    } else {
        Write-Warning "runtime\bin\rvc-client.exe missing - Python RVC client fallback will be used"
    }
} else {
    Write-Warning "No python runtime under $RuntimeDir; dist will NOT be runnable. Run stage-runtime.ps1 first."
}

# sanity: launcher expects runtime\python\pythonw.exe + app.py
if ((Test-Path (Join-Path $Dist "runtime\python\pythonw.exe")) -and (Test-Path (Join-Path $Dist "app.py"))) {
    Write-Step "Dist sanity: app.py + runtime\python\pythonw.exe + VirtualLive.exe present"
} else {
    Write-Warning "Dist is incomplete: runtime\python\pythonw.exe and/or app.py missing under $Dist"
}

$distSize = (Get-ChildItem -LiteralPath $Dist -Recurse -Force -File -ErrorAction SilentlyContinue | Measure-Object -Property Length -Sum).Sum
Write-Step ("Staged {0} files, {1:N0} MB -> {2}" -f (Get-ChildItem -LiteralPath $Dist -Recurse -Force -File | Measure-Object).Count, ($distSize / 1MB), $Dist)

if ($SkipIscc) {
    Write-Step "Skipping ISCC (-SkipIscc). Stage ready at $Dist"
    exit 0
}

# ---------------------------------------------------------------------------
# 5. Locate ISCC and compile
# ---------------------------------------------------------------------------
if (-not $Iscc) {
    $cands = @(
        (Get-Command ISCC.exe -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source),
        "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
        "C:\Program Files\Inno Setup 6\ISCC.exe",
        (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\Antigravity IDE\resources\app\node_modules\innosetup\bin\ISCC.exe")
    ) | Where-Object { $_ -and (Test-Path $_) }
    if (-not $cands) {
        Fail "ISCC.exe not found. Install Inno Setup 6 (https://jrsoftware.org/isdl.php) or pass -Iscc <path>."
    }
    $Iscc = $cands | Select-Object -First 1
}
Write-Step "ISCC: $Iscc"
$iss = Join-Path $PSScriptRoot "VirtualLive.iss"
if (-not (Test-Path $iss)) { Fail "Installer script not found: $iss" }

& $Iscc "/Q" "/DDistDir=$Dist" "/DStageDir=$Repo" "$iss"
if ($LASTEXITCODE -ne 0) { Fail "ISCC failed with exit code $LASTEXITCODE" }

$setup = Get-ChildItem -LiteralPath $StageOut -Filter "VirtualLive-Setup-*.exe" -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending | Select-Object -First 1
if (-not $setup) { Fail "ISCC reported success but no VirtualLive-Setup-*.exe found in $StageOut" }
$sha = (Get-FileHash -Algorithm SHA256 -LiteralPath $setup.FullName).Hash.ToLower()
Write-Step ("Installer: {0} ({1:N1} MB)" -f $setup.FullName, ($setup.Length / 1MB))
Write-Host ("SHA256 {0}  {1}" -f $sha, $setup.Name)
exit 0
