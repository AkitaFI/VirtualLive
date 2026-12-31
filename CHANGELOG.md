# Changelog

All notable changes to VirtualLive are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
the project uses [Semantic Versioning](https://semver.org/).

## [1.0.0] — 2026-12-30

First public release: one desktop app for real-time voice conversion and face
swap, with shared Colab T4 support, a built-in installer tab, and installers
for Windows, Linux and macOS.

### Added

**Unified application**

- Single entry point `app.py` and dark shell (`vl/shell.py`) with three tabs:
  **Голос** (Voice), **Замена лиц** (Face swap), **Установка** (Install).
  Tabs are created lazily and embeddable (`VoiceTab`, `FaceSwapTab`,
  `InstallTab`), share one window and shut down cleanly.
- **Install tab** (`vl/install_tab.py`, `vl/installer.py`, `vl/drivers.py`,
  `vl/downloads.py`, `vl/catalog.py`): environment check, virtual-cable
  drivers, base voice models, face-swap models, voice catalog/import/URL,
  Colab accounts sign-in, diagnostics, about/license/paths.
- Download manager with progress, cancel, resume (HTTP Range), size/SHA-256
  checks, safe ZIP extraction (path-traversal protection) and retries.
- Download catalog (`vl/catalog.py`) as the single source of URLs/sizes/hashes
  for `vl-base-models.zip`, `voice-demo.zip`, face models and drivers;
  overridable via `VL_RELEASE_BASE` / `VL_CATALOG_FILE`.

**Voice (RVC v2, ONNX)**

- Real-time voice conversion: mic → Rust streaming client (`rvc-client`) or
  Python client (`voice/client_rvc.py`) → RVC server (Colab T4 or local) →
  virtual audio cable.
- Cross-platform Colab runtime (`voice/colab_runtime.py`): per-account isolated
  profiles (`voice/accounts/accountN`), OAuth login helper
  (`voice/tools/login_helper.py`), T4 bring-up with retries, SSH tunnel,
  bootstrap over the reverse tunnel (scripts, base models and the selected
  voice are pulled from the PC's static server at `127.0.0.1:19000`; no
  hard-coded voice id and no hard-coded cloud-pack zip required).
- Local voice server (`voice/local_rvc_up.py`, port 8767) as a fallback and
  fast path; Windows uses DirectML (`onnxruntime-directml`), Linux/macOS
  `onnxruntime` (CUDA/CoreML where available), CPU always works.
- **Watchdog / auto-reconnect** (`voice/watchdog.py`,
  `voice/voice_tab.py`): while voice is running, `/health` and the tunnel are
  probed every ~15 s; 3 consecutive failures (not caused by the Stop button)
  close the tunnel, mark the account, bring up a new T4 (or another account),
  re-sync scripts/models/voice and restart the client automatically. A dead
  client is restarted (bounded retries, counter resets after a stable run).
  Manual Stop or window close never auto-reconnects.
- Voice library (`voice/voices.py`): import RVC/Mimicore `.zip` or folders,
  registry `voice/voices/voices.json` (empty by default), demo voice from the
  release, delete, rename, default voice.
- Voice training (`voice/voice_ui.py`, `voice/train_manager.py`): record from
  mic/files/folder, prepare a 48 kHz dataset, train RVC v2 on the Colab T4,
  poll progress, import the finished voice automatically.
- Voice UI: device pickers (mic / virtual cable / monitor), pitch, index
  rate, gain, AGC, noise suppression, gate, autotune options, live log,
  "hear myself" monitoring.

**Face swap (InsightFace inswapper_128, ONNX)**

- Photo, video and webcam face swap in one tab; source-face and target
  selection, largest/all faces, detection size, face index.
- **DLC-look** (`faceswap/dlc_look.py`): soft DLC mask, forehead mask, mouth
  mask ("keep my mouth"), Poisson seamless blend, opacity, sharpness, LAB
  colour matching, temporal interpolation, optional GFPGAN-1024 enhancement.
  Independent implementation, no DLC code.
- Shared-T4 service (`faceswap/fs_service.py`) co-located with the RVC server
  on the same Colab runtime (port 8766, proxied as `/fs/*` through the RVC
  server); shared backend (`faceswap/shared_backend.py`) uses the same T4,
  tunnel and account as voice. Local backend (`faceswap/engine.py`) works
  without Colab.
- Webcam live pipeline (`faceswap/webcam_live.py`): tracking, async swap,
  preview window and OBS Virtual Camera / v4l2loopback via `pyvirtualcam`
  (best effort), camera enumeration per OS.
- Cross-platform engine: providers per OS, per-OS camera backends, ffmpeg via
  `imageio-ffmpeg`, outputs/logs under `faceswap/`.

**Platform integration**

- Windows: Inno Setup 6 installer (Russian + English) into
  `%LOCALAPPDATA%\Programs\VirtualLive`, desktop/Start-menu shortcuts, launch
  after install, uninstall entry; VB-Cable is **not bundled** — when not
  already installed, the official package is downloaded from vb-audio.com and
  installed by the author's elevated setup, followed by a reboot prompt
  (`shutdown /r /t 10`); an existing VB-Cable installation is detected
  (registry / Program Files) and left untouched with no reboot prompt.
- Rust launcher `VirtualLive.exe` (`packaging/launcher-rs`): GUI subsystem, no
  console, runs `runtime\python\pythonw.exe app.py <args>` from its own
  directory, forwards the exit code, native message box if runtime/app is
  missing.
- macOS: `VirtualLive.app` bundle (shell launcher → bundled
  `runtime/python/bin/python3`, `Info.plist`, `.icns`), zip and `.dmg` with
  «Установить VirtualLive.command» (copies to `~/Applications`, Desktop
  shortcut, ad-hoc codesign); BlackHole 2ch installed from the Install tab.
- Linux: `VirtualLive-1.0.0-linux-x64.tar.gz` with `install.sh` (installs to
  `~/.local/share/VirtualLive`, menu + Desktop entries, PipeWire/PulseAudio
  `VirtualLive_Cable` null-sink, launch) and `VirtualLive-1.0.0-linux-amd64.deb`
  (`/opt/virtuallive` + `/usr/bin/virtuallive` first-run copy wrapper).
  `scripts/linux_virtual_cable.sh` sets up the null-sink, PulseAudio fallback
  and autostart.
- CI: `.github/workflows/release.yml` builds Windows installer, Linux tar.gz +
  deb and macOS arm64/x64 dmg + zip on `v*` tags or manual dispatch, uploads
  them to the GitHub Release (never touching `vl-base-models.zip`,
  `voice-demo.zip` or other existing assets) and publishes a merged
  `SHA256SUMS.txt`.
- Runtime staging: `packaging/windows/stage-runtime.ps1` and
  `packaging/stage-runtime-unix.sh` build the bundled runtime from
  python-build-standalone 3.11.18 (20261215) + pinned requirements +
  `rvc-client`; requirements are split into `base.txt`, `win.txt`,
  `linux.txt`, `mac.txt`, `colab.txt` with a verification matrix in
  `packaging/requirements/README.md`.
- Branding: generated `assets/virtuallive.png`, `virtuallive_256.png`,
  `virtuallive.ico` (16–256) and `virtuallive.icns`, used by the installer,
  shortcuts, `.desktop`, `Info.plist` and the launcher exe.

**Documentation**

- `README_RU.md` (primary) and `README.md` (English): features, requirements,
  per-OS installation, first-run Install tab, voice/face-swap usage, voice
  training, Colab accounts and auto-reconnect, privacy, honest platform status
  and limitations, building from source, troubleshooting, licenses.
- `THIRD_PARTY.md` (components, models, licenses, non-commercial InsightFace
  terms, DLC/AGPL reference-only, VB-Cable/BlackHole not bundled),
  `SECURITY.md`, `CONTRIBUTING.md`, this changelog, `docs/DEV_SPEC.md`.
- Release assets documented: `VirtualLive-Setup-1.0.0.exe`,
  `VirtualLive-1.0.0-linux-x64.tar.gz`, `VirtualLive-1.0.0-linux-amd64.deb`,
  `VirtualLive-1.0.0-macos-arm64.dmg`/`.zip`,
  `VirtualLive-1.0.0-macos-x64.dmg`/`.zip`, `SHA256SUMS.txt`,
  `vl-base-models.zip` (~262 MB), `voice-demo.zip` (~127 MB).

### Changed

- Renamed/reorganised old modules into the unified product: `wincolab.py` →
  `voice/colab_runtime.py`, `win_login.py` → `voice/tools/login_helper.py`,
  `rvc-cloud` → `voice`, `faceswap/ui.py` → `faceswap/fs_tab.py`; UI strings
  now say «VirtualLive — голос» / «VirtualLive — замена лиц» /
  «VirtualLive · Установка».
- `faceswap/requirements.txt` now uses OS markers and pins; packaging
  requirements are the source of truth for CI/runtime builds.
- Removed personal defaults: no hard-coded `rvc_voice`, no bundled accounts,
  no `tmpfiles.org` mirrors, no personal paths in code/UI.
- Auto mode falls back to local voice inference when no Colab T4 is available
  (and reports it honestly instead of claiming an error code).

### Fixed

- Base models/voice are transferred to the Colab runtime over the tunnel
  instead of requiring a pre-built `RVC-Voice-Cloud-Pack.zip`.
- Multi-account Colab isolation and token detection across Windows/macOS/Linux
  keyring paths.
- Safe ZIP extraction, download resume and SHA-256 checks for large assets.
- Unicode/cyrillic paths for photo/video I/O on Windows
  (`imread_unicode`/`imwrite_unicode`) and Tk dialogs.
- Face-swap shared backend no longer uses a hard-coded account order; it uses
  the account registry order and the same account as voice.

### Known limitations

- **Windows** is the only platform tested on real hardware in this release
  (installer, voice, face swap, VB-Cable). **Linux and macOS builds are
  produced in CI and smoke-tested only** (imports, bundle/package structure,
  archive checks) and were **not** verified on physical hardware with
  PipeWire/BlackHole, cameras or Colab.
- Colab T4 is a free, shared Google resource: capacity (503), idle stops
  (10–30 min) and policy changes are outside our control; auto-reconnect
  mitigates idle stops but cannot guarantee a T4.
- InsightFace face models are **non-commercial research** models; commercial
  use requires a license from InsightFace.
- Virtual camera requires OBS Studio (Windows/macOS/Linux) or v4l2loopback
  (Linux, best effort); Linux virtual camera support is experimental.
- Builds are not code-signed (macOS ad-hoc signed; Windows SmartScreen warns).
- GPU acceleration for local voice depends on OS/provider: DirectML on
  Windows, CUDA/CoreML if a matching ONNX Runtime build is installed, CPU
  otherwise.

## [Unreleased]

- Nothing yet.

[1.0.0]: https://github.com/AkitaFI/VirtualLive/releases/tag/v1.0.0
