# VirtualLive

**Real-time voice changer + face swap in one desktop app.**

VirtualLive brings together two tools in a single window: an **RVC v2 voice
changer** (running on your own free Google Colab T4 or locally on your
GPU/CPU) and **face swap** for photos, videos and webcam, powered by the actual
**Deep-Live-Cam 2.2 processing pipeline** (vendored and modified for
VirtualLive, AGPL-3.0; InsightFace inswapper + buffalo_l). Both engines can
share **one Colab T4 and one SSH tunnel**, or run completely locally without
sending audio/video to the cloud.

> **Language:** English (this file) · Русский: [README_RU.md](README_RU.md)

[![License: AGPL-3.0](https://img.shields.io/badge/license-AGPL--3.0-blue.svg)](LICENSE)
[![Release](https://img.shields.io/github/v/release/AkitaFI/VirtualLive)](https://github.com/AkitaFI/VirtualLive/releases)

> **Open source, no data collection, your responsibility.** VirtualLive is free
> and open-source software (AGPL-3.0), provided **“as is”, without warranty** of
> any kind. The maintainers **do not collect, receive, store or transmit** your
> data — there is no telemetry, no analytics and no account with us. **You are
> solely responsible** for how you use the app and for what you create: voice
> cloning, impersonation, face swap, deepfakes, other people's data, copyright,
> platform rules and local law. Read
> [License, open source, data and responsibility](#license-open-source-data-and-responsibility)
> before you use it.

---

## Contents

- [Features](#features)
- [How it works](#how-it-works)
  - [Rust and Python: what runs where, and resource usage](#rust-and-python-what-runs-where-and-resource-usage)
- [Requirements](#requirements)
- [Installation](#installation)
  - [Windows](#windows)
  - [macOS](#macos)
  - [Linux](#linux)
- [First run: the Install tab](#first-run-the-install-tab)
- [Updates](#updates)
- [Usage](#usage)
  - [Voice](#voice)
  - [Face swap](#face-swap)
  - [Training your own voice](#training-your-own-voice)
- [Colab accounts and automatic reconnection](#colab-accounts-and-automatic-reconnection)
- [Privacy and security](#privacy-and-security)
- [Reporting bugs](#reporting-bugs)
- [Platform status and honest limitations](#platform-status-and-honest-limitations)
- [Building from source](#building-from-source)
- [Troubleshooting](#troubleshooting)
- [MCP: let an AI speak with your voice](#mcp-let-an-ai-speak-with-your-voice)
- [License, open source, data and responsibility](#license-open-source-data-and-responsibility)
- [License and third parties](#license-and-third-parties)
  - [Why Google Drive is not used](#why-google-drive-is-not-used)

---

## Features

**Voice (RVC v2, ONNX)**

- Real-time voice conversion: microphone → RVC server → virtual audio cable →
  games/Discord/streams hear your new voice.
- Two modes: **Colab T4** (free Google GPU, your own account) or **local**
  (this PC's GPU via DirectML/CUDA/CoreML, or CPU).
- Low-latency streaming Rust client (`rvc-client`); Python client as fallback.
- Voices: demo voice from the release, `.zip`/folder import (RVC/standard
  export), direct-URL download.
- Train your own voice on a Colab T4 (recordings → dataset → training →
  automatic import of the finished voice). **Progress is saved on your PC**:
  if the T4 drops or its time runs out, training resumes from the last
  checkpoint on a new T4 (see [training](#training-your-own-voice)).
- Auto-recovery: if the Colab T4 goes idle or the tunnel drops (not because
  you pressed Stop), the app brings up a new T4 and restarts the client on its
  own — see [automatic reconnection](#colab-accounts-and-automatic-reconnection).
- **MCP server**: an AI assistant can speak text and convert audio with your
  voices locally — see [MCP](#mcp-let-an-ai-speak-with-your-voice).

**Face swap (Deep-Live-Cam 2.2 pipeline, inswapper_128, ONNX)**

- Photos, videos and webcam in real time.
- **Real Deep-Live-Cam 2.2 processing pipeline** — vendored and modified for
  VirtualLive under `faceswap/dlc/` (AGPL-3.0): InsightFace `buffalo_l`
  detection/recognition/landmarks, `inswapper_128` swap, Deep-Live-Cam
  masking and paste-back, GFPGAN-1024 face enhancement, live face tracker and
  the in-memory FFmpeg video pipeline. The same pipeline runs locally and in
  the shared Colab T4 service.
- Look controls: soft DLC mask, optional forehead and mouth masks ("keep my
  mouth"), Poisson blending, opacity, sharpness, colour matching (LAB), frame
  interpolation for smoothness, optional GFPGAN-1024 face enhancement.
- The previous in-house look remains available as **legacy mask modes**
  ("Soft (ours)", "Multiband") for comparison and fallback; the API also
  accepts `insightface` paste-back, but the UI exposes only the three modes
  above.
- Multi-face detection and swap (largest face by default, or all faces),
  source-face picker, detection accuracy.
- Output: files in `faceswap/outputs`, preview window and/or a virtual camera
  (OBS Virtual Camera; on Linux OBS/v4l2loopback, best effort).
- Two backends: **shared Colab T4** (the same T4 as the voice changer — one
  session for both) or **local** (DirectML/CUDA/CoreML/CPU).
- Models (`inswapper_128.onnx`, `buffalo_l`, optional `gfpgan-1024.onnx`) are
  **not bundled**: they are downloaded into `faceswap/models` from their
  original sources (see [Requirements](#requirements) and
  [THIRD_PARTY.md](THIRD_PARTY.md)).

**Unified shell and setup**

- Three tabs: **Voice**, **Face swap**, **Install**.
- **Two languages: English (default) and Russian** — an `EN | РУ` switch in the
  sidebar; the choice is remembered.
- Monochrome “liquid glass” design (iOS 26): black-and-white palette, round
  pill buttons, smooth animations, download progress with percent, speed and
  ETA.
- The Install tab checks the environment and installs drivers, models, voices
  and Colab accounts — everything is downloaded with one click, no manual
  archives.
- Virtual cable: VB-Cable (Windows), BlackHole 2ch (macOS), a PipeWire/
  PulseAudio null-sink named `VirtualLive_Cable` (Linux).
- Portable layout: the app and all of its data live in a single folder
  (Windows: `%LOCALAPPDATA%\Programs\VirtualLive`; macOS:
  `~/Applications/VirtualLive.app`; Linux: `~/.local/share/VirtualLive`).
- License: **AGPL-3.0** (includes vendored Deep-Live-Cam 2.2 in
  `faceswap/dlc/`); see [NOTICE.md](NOTICE.md) and
  [THIRD_PARTY.md](THIRD_PARTY.md).

---

## How it works

![How VirtualLive works: PC → VirtualLive → Google account → Colab T4 → VirtualLive → VB-Audio Virtual Cable → games, Discord, streams](docs/architecture.jpg)

> Diagram: **PC** → microphone input → **VirtualLive** (capture and send voice) → **Google account** (authorization) → **Google Colab T4** (AI processing & training; scripts, models and voices are transferred from your PC over the tunnel — Google Drive is not used) → **VirtualLive** (receive processed voice) → **VB-Audio Virtual Dynamic** (virtual microphone) → games, Discord, streams. Latency: **0.5–1 s.** (The picture is older than the app and still shows "Google Drive"; VirtualLive does not request Drive access — see [PRIVACY.md](PRIVACY.md) and [Why Google Drive is not used](#why-google-drive-is-not-used).)

```
┌──────────────────────── VirtualLive (your PC) ─────────────────────────┐
│  Voice tab                 Face swap tab              Install tab      │
│  mic → RVC client          photo / video / webcam     drivers, models, │
│        │                   (InsightFace inswapper)    voices, Colab    │
│        ▼                                                               │
│  virtual cable ◄──────── audio/video ──────── game, Discord, OBS, stream│
└───────────────┬────────────────────────────────────────────────────────┘
                │  SSH tunnel (colab-cli)
                ▼
┌──────────────────────── Google Colab T4 (free) ───────────────────────┐
│  server_streaming.py :8765 — RVC v2 (contentvec + rmvpe + voice.onnx)  │
│  fs_service.py       :8766 — face swap (inswapper + buffalo_l)         │
│  one T4 and one tunnel for both engines ("Colab T4" / "Auto" mode)     │
└────────────────────────────────────────────────────────────────────────┘
```

- **Colab T4** — Google's free cloud GPU. You need **your own** Google account
  with Colab access; sign-in happens in the browser through VirtualLive's own
  helper (`voice/tools/login_helper.py`), which reuses `colab-cli`'s installed-app
  OAuth client with a loopback redirect and asks **only for the three Colab
  scopes**. The token is stored only on your computer (inside the account
  profile).
- **Local** — the same ONNX models run on your PC. Voice runs through a local
  server (port 8767); face swap runs in the local engine. On Windows the voice
  server uses `onnxruntime-directml` (any DX12 GPU); CUDA is also possible on
  Linux/Windows, and CoreML/CPU on macOS. CPU works but adds latency.
- **Auto** — if the T4 is unavailable (no free T4 / 503), the app falls back
  to the local server when one is available.

### Rust and Python: what runs where, and resource usage

VirtualLive is a **mixed Rust + Python desktop app**; it is not written in Rust
alone:

- **Rust** — the Windows launcher **`VirtualLive.exe`**
  (`packaging/launcher-rs`, a tiny GUI launcher that starts the bundled
  `runtime\python\pythonw.exe app.py`; it contains no app logic) and the **RVC
  audio client `rvc-client`** (`voice/rvc-client-rs`; it captures the
  microphone, does the light DSP, talks HTTP to the RVC server and plays the
  result into the virtual cable). The Rust client is used **by default** for low
  CPU/RAM on the PC: the app logs it as “Rust, ~10 MB RAM” versus the Python
  fallback (`voice/client_rvc.py`).
- **Python 3.11** (bundled runtime, `runtime/python`) — the UI, the Install tab
  and the actual **voice and face-swap engines** (ONNX Runtime, InsightFace,
  the vendored Deep-Live-Cam pipeline, training management). The heavy AI stack
  is Python, so the engines stay Python; the Rust pieces are the launcher and
  the latency/RAM-sensitive client.

What that means for your PC's resources:

- **Colab mode** — the heavy RVC/face-swap inference (and training) runs on the
  T4, not on your PC. On the PC only the UI, the Rust audio client and the
  HTTP/SSH tunnel run. Voice and face swap share one T4 and one tunnel; face-swap
  photos/videos are sent to your T4 and the results come back over the same
  tunnel. The webcam intentionally always runs **locally** (Colab would add
  ~1 s latency per frame).
- **Local mode** — the same ONNX models run on your PC's GPU (DirectML / CUDA /
  CoreML) or CPU; the Rust client still handles the audio path. Loading the
  local voice models takes several seconds (≈5–10 s; e.g. ≈7 s in the dev
  log), and face swap loads its models once on first use (≈10 s locally on the
  dev machine) and then reuses them.
- **CPU threads** — the RVC server accepts `--threads` for ONNX Runtime
  intra-op threads (0 = ONNX Runtime default); on the Colab runtime
  `OMP_NUM_THREADS=8` is set. `--threads` lets you cap CPU use of the server
  when it runs on your PC.
- **Stopping** — **“■ Stop”** stops the voice client and the session it uses
  (the automatic client restart/reconnect never runs after a manual stop); the
  Rust client also exits on **Ctrl+C** when run manually.

---

## Requirements

| | Minimum | Recommended |
|---|---|---|
| OS | Windows 10/11 x64 · macOS 12+ (arm64 or x64) · Linux x86_64 (glibc ≥ 2.28: Ubuntu 22.04+, Debian 12+, Fedora 38+) | Windows 11 / macOS 14+ / Ubuntu 24.04 |
| RAM | 8 GB | 16 GB |
| Disk | ~3 GB (app + runtime) + ~1.5 GB (models) + voices | 5 GB free |
| GPU | optional (Colab T4 or CPU) | NVIDIA GTX 1060+ / any DX12 GPU for local mode |
| Account | A Google account with Google Colab access | — |
| Network | Internet for Colab and model/voice downloads | 10 Mbit/s+ |
| Other | OpenSSH client (`ssh`/`ssh-keygen`), audio output, microphone | webcam for live face swap |

> **Important:** voice mode needs a **virtual audio cable** (VB-Cable /
> BlackHole / PipeWire null-sink) so games or Discord can select the converted
> voice as a microphone. The Windows installer offers to install VB-Cable;
> macOS and Linux configure the cable through the Install tab → Drivers (on
> Linux also via `install.sh`).

Models and voices are **not** bundled in the installer or in the repository —
they are downloaded from the Install tab:

| Item | Where | Size |
|---|---|---|
| Base voice models (`contentvec.onnx`, `rmvpe.onnx`, `mel_basis.npy`) | release `v1.3.2`, `vl-base-models.zip` | ~262 MB |
| Demo voice "Amelia" (RVC v2, 48 kHz, TITAN Medium, 216 epochs) | release `v1.3.2`, `voice-demo.zip` | ~127 MB |
| Face-swap models: `inswapper_128.onnx`, `buffalo_l.zip`, `gfpgan-1024.onnx` (optional) | HuggingFace / GitHub InsightFace (links in the app) | ~554 + ~289 + ~366 MB |
| VB-Cable (`VBCABLE_Driver_Pack45.zip`) | vb-audio.com (official site) | ~1.3 MB |
| BlackHole 2ch (`BlackHole2ch-0.7.1.pkg`) | existential.audio (official site) | ~100 KB |

---

## Installation

Releases: **https://github.com/AkitaFI/VirtualLive/releases/latest**

### Windows

1. Download **`VirtualLive-Setup-1.3.2.exe`** and run it.
2. The installer puts the app into `%LOCALAPPDATA%\Programs\VirtualLive`
   (no admin rights are needed for the app itself; you can choose another
   folder).
3. On the tasks page keep checked:
   - "Create a desktop shortcut";
   - "Install the VB-Cable driver (recommended)";
   - "Check for updates automatically" (on by default; you can turn it off now
     or later in Install tab → Updates).
4. If VB-Cable is **not installed yet**, the installer downloads the official
   package from vb-audio.com and runs the author's own setup (Windows will ask
   for UAC confirmation). After the driver is installed you will be asked to
   **reboot** (recommended; `shutdown /r /t 10`). If you choose No, the cable
   will start working after your next reboot.
5. If VB-Cable is **already installed** (detected via the registry key
   `HKLM\SOFTWARE\VB-Audio\VBCABLE` or the file
   `C:\Program Files\VB\CABLE\VBCABLE_Setup_x64.exe`), the installer leaves it
   untouched, downloads nothing and does not offer a reboot.
6. VirtualLive starts after setup (or launch the **VirtualLive** shortcut).

> **VB-Cable is not bundled.** The author's license (Vincent Burel,
> vb-audio.com) forbids integrating the package into another installation
> procedure, so VirtualLive always downloads the official package from the
> author's site. VB-Cable is donationware — if it helps you, please support
> the author at vb-audio.com. You can also install the driver later:
> Install tab → Drivers → "Install VB-Cable" (same official package).

**Silent install (automation):**
`VirtualLive-Setup-1.3.2.exe /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /TASKS="desktopicon,startmenuicon,autoupdate"`.
Without the `vbcable` task the driver is not touched; with it, it is installed
only if not already present. On a silent upgrade the existing auto-update
preference (`cache\update_prefs.json`) is kept untouched.

### macOS

1. Download **`VirtualLive-1.3.2-macos-arm64.dmg`** (Apple Silicon) or
   **`VirtualLive-1.3.2-macos-x64.dmg`** (Intel Mac).
2. Open the `.dmg` and run **"Установить VirtualLive.command"** (or drag
   `VirtualLive.app` into `~/Applications`). The script copies the app to
   `~/Applications/VirtualLive.app`, adds a Desktop shortcut and offers to
   launch it.
3. On first launch macOS may warn that the app is from an unidentified
   developer (the build is not notarized): **right-click → Open → Open**
   (once).
4. The virtual cable **BlackHole 2ch** is installed from the app:
   **Install → Drivers → "Install BlackHole"**. The app downloads the official
   `BlackHole2ch-0.7.1.pkg` from existential.audio and runs the installer with
   administrator rights (your password is required). BlackHole is not bundled.
   After that choose **BlackHole 2ch** as the voice output device in
   VirtualLive and as the microphone in your game/Discord.
5. If you prefer a zip: `VirtualLive-1.3.2-macos-<arch>.zip` contains
   `VirtualLive.app` and the same `Установить VirtualLive.command`.

> macOS builds are ad-hoc signed (`codesign --sign -`) and not notarized. That
> is expected for an open-source project without an Apple Developer ID; see
> step 3.

### Linux

The main format is **`VirtualLive-1.3.2-linux-x64.tar.gz`**:

```bash
tar -xzf VirtualLive-1.3.2-linux-x64.tar.gz
cd VirtualLive-1.3.2-linux-x64
./VirtualLive/install.sh
```

`install.sh`:
- copies the app into `~/.local/share/VirtualLive` (all data stays in a
  writable user folder);
- creates a menu entry (`~/.local/share/applications/virtuallive.desktop`) and
  a Desktop shortcut;
- configures the PipeWire/PulseAudio virtual cable `VirtualLive_Cable`
  (skip with `--no-cable`, or install later from the Install tab);
- launches VirtualLive.

Options: `--no-cable`, `--no-launch`, `--dir DIR`. No root required.

**Bonus — `.deb`** (`VirtualLive-1.3.2-linux-amd64.deb`):

```bash
sudo apt install ./VirtualLive-1.3.2-linux-amd64.deb
virtuallive
```

The `.deb` installs the payload to `/opt/virtuallive`; the `/usr/bin/virtuallive`
wrapper copies the app into `~/.local/share/VirtualLive` on first launch
(because the app keeps all of its data under its own root) and runs it from
there. `.deb` dependencies are listed in `control`; install `libasound2`,
`libportaudio2`, `libgl1`, `xdg-utils`, `openssh-client` if needed.

Linux requirements: x86_64, glibc ≥ 2.28, X11 or XWayland, PipeWire or
PulseAudio, `ssh`/`ssh-keygen`, `xdg-utils`. For a virtual camera — OBS Studio
(OBS Virtual Camera) or `v4l2loopback` (best effort).

---

## First run: the Install tab

Open VirtualLive and go to the **Install** tab (Установка). Press
**"Refresh"** — the app checks:

- the virtual cable (VB-Cable / BlackHole / `VirtualLive_Cable`);
- base voice models (`cloud-pack/voice`);
- face-swap models (`faceswap/models`);
- installed voices;
- Colab accounts (count and token presence);
- the SSH key (`~/.ssh/id_ed25519`, generated automatically);
- Colab CLI (bundled in the runtime);
- the bundled Python runtime.

Then work through the cards:

1. **Drivers.** "Install VB-Cable" (Windows) / "Install BlackHole" (macOS) /
   "Create the VirtualLive_Cable cable" (Linux). On Windows a reboot is needed
   after installing VB-Cable (the app offers it).
2. **Models.**
   - "Base voice models" (~262 MB) — `vl-base-models.zip` from the release;
   - "Face-swap models" (~1.2 GB) — `inswapper_128.onnx`, `buffalo_l.zip` and
     optionally `gfpgan-1024.onnx` (face enhancement);
   - **"Download everything needed"** — does all of the above in one go.
3. **Voices.** Download the demo voice from the catalog, import your own voice
   from a `.zip`/folder, or download it from a direct URL. Voices can be
   imported, deleted and trained (see below).
4. **Colab accounts.** "Sign in with Google…" opens the browser; sign in with
   **your own** Google account (Colab access required). The request asks for
   **Colab only** — `colaboratory`, `userinfo.email` and `openid`; no Google
   Drive, profile or cloud-platform access. You can add several accounts — the
   app switches between them when one has no free T4. The same card also has a
   read-only **Google permissions** box: it lists the three requested scopes
   and, for the selected account, the scopes actually stored in its token,
   flagging any legacy Drive/profile/cloud-platform grants. Use **"Reconnect
   Google (Colab only)"** on such an account to revoke the old grant and sign
   in again with the reduced scope set. Accounts are not part of the build.
   The same card has **"Manage Google account"**: pick an account and either
   **"Revoke Google access"** (revokes the account's Google grant at
   `oauth2.googleapis.com/revoke` and clears the local token; the profile
   folder stays and the account is shown as awaiting sign-in) or **"Remove
   account"** (confirmation dialog; revokes the grant best-effort and deletes
   the local profile `voice/accounts/accountN`, switching the active account to
   the next one; voices, models and settings are not touched; cannot be
   undone). You can always revoke manually at
   <https://myaccount.google.com/permissions>.
5. **Updates** — current version, the "Check for updates automatically"
   switch, "Check now" and, when a newer release exists, "Download & install"
   (see [Updates](#updates)).
6. **About.** Version, GitHub link, license, app folders, a short disclaimer
   (open source, no data collection, your responsibility) and buttons to
   report a bug / open the security, privacy and license pages (they open the
   same GitHub issue templates and docs as the links below).

Once models are installed and you are signed in to Colab, move to the Voice or
Face swap tab.

> All long operations run in the background with progress and cancel; errors
> are shown as text in the tab log.

---

## Updates

VirtualLive can check GitHub Releases for a newer version from the **Install
tab → Updates** card (the current version is also shown in the sidebar):

- **“Check for updates automatically (once a day)”** — on by default; checks at
  most once per 24 h in the background (cached in `cache/ui_settings.json`) and
  shows a notice if a newer version exists. Turn it off any time; the choice is
  saved (the checker currently runs when the Install tab is opened; the Windows
  installer has a matching setup task that writes the same preference;
  `VL_AUTO_UPDATE=0` disables auto-check via environment).
- **“Check now”** — a manual check. Offline or GitHub unavailable is shown
  non-fatally (“couldn't check updates”); “You have the latest version.” when
  up to date.
- **“Download & install {version}”** — appears only when a newer release
  exists. It downloads the platform installer into `cache/updates/`
  (resumable, with progress and Cancel), verifies its size and, when the
  release provides `SHA256SUMS.txt`, its **SHA-256** (mismatch → the downloaded
  file is deleted and an error is shown). Nothing is ever installed silently.
  - **Windows:** the Inno Setup installer is then started silently
    (`/SILENT /SUPPRESSMSGBOXES /NORESTART`) and VirtualLive closes itself.
    The installer is per-user and **preserves voices, accounts, models and
    settings** (`voice/voices/voices.json` is only written on a first install).
  - **Linux / macOS:** automatic install is not supported — the downloaded
    file is saved to `cache/updates/`, the card shows its path, and the release
    page link is available; download/replace the app manually (`install.sh` /
    `Установить VirtualLive.command` keep your voices, accounts and models).
- The update check only talks to `api.github.com` and GitHub release asset
  URLs (a plain GET with a generic User-Agent) — no data about you is sent.

---

## Usage

### Voice

1. **Voice** tab. Pick a voice from the list (if empty, install the demo voice
   or your own from the Install tab).
2. Check the devices: **microphone** (your real mic) and **output** (the
   virtual cable: `CABLE Input (VB-Audio Virtual Cable)` on Windows,
   `BlackHole 2ch` on macOS, `VirtualLive_Cable` on Linux).
3. Choose where to compute: **Auto** (Colab T4, local fallback when
   unavailable), **Colab T4**, or **Local** (if you have a GPU/CPU). The mode
   can also be set with `--local`, `--cloud`, `--autostart`, `--monitor`.
4. Press **"▶ Start voice"**. The app brings up a T4 (or the local server),
   bootstraps scripts, base models and the selected voice, and starts the
   streaming client. Voice never starts by itself when the window opens.
5. In your game/Discord/stream choose **microphone**:
   - Windows: `CABLE Output (VB-Audio Virtual Cable)`;
   - macOS: `BlackHole 2ch`;
   - Linux: `VirtualLive_Cable` (Monitor).
6. Tune to taste: pitch (semitones), feature index rate, gain/AGC, noise
   suppression, gate; you can enable "hear myself" monitoring.
7. **"■ Stop"** stops voice and it is **never** restarted automatically (see
   the next section).

Tip: local mode on Windows uses DirectML (`onnxruntime-directml`) — any DX12
GPU works; on Linux/Windows with NVIDIA, CUDA may also be used, and on macOS
CoreML/CPU. CPU works but has higher latency.

### Face swap

1. **Face swap** tab (Замена лиц).
2. **Source face** ("Whose face to paste"): "Load face photo…" — pick a
   front-facing, close-up, well-lit photo. The app detects the face and shows
   a preview.
3. Choose the target:
   - **Photo** → "Choose photo…" → "Swap face on photo";
   - **Video** → "Choose video…" → "Process video" (sound is preserved via
     ffmpeg);
   - **Webcam** → "Find cameras", pick a camera → "Start camera".
4. **Compute where:** "Colab T4" (shared with the voice changer: one T4 and
   one tunnel for both) or "Local" (nothing leaves your PC).
5. **Deep-Live-Cam look settings** (the vendored DLC 2.2 pipeline): mask mode
   ("DLC (soft oval)" is the default and uses the vendored DLC paste-back;
   legacy "Soft (ours)" and "Multiband" mask modes remain selectable as a
   fallback), forehead mask, "Keep my mouth" (mouth mask), Poisson blend,
   opacity, sharpness, colour matching (LAB), frame interpolation (smoothness),
   "Face enhancement" (GFPGAN-1024, faster on Colab).
6. **Target faces:** by default the largest detected face is swapped; enable
   "all faces" to swap every detected face. There is no face-mapping UI.
7. Results are saved to `faceswap/outputs` ("Open output folder" button). For
   live use, enable the virtual camera so games/streams see the result as a
   webcam (OBS Virtual Camera required).

Rough speed expectations (on a T4): photos — seconds; video — around ~10 fps;
locally on a 4 GB GPU — noticeably slower. Exact numbers depend on clip length,
face size and enabled enhancements.

### Training your own voice

1. Voice tab → **"Create voice"** (training).
2. Collect recordings: from the microphone, from files, or from a folder
   (WAV/FLAC/MP3/OGG/M4A…). Clean speech without music or echo; 5–15 minutes of
   speech is a good base.
3. Choose quality and epochs (60 ≈ 10–25 min, 150 ≈ 30–60 min, 250 ≈ 1–2 h;
   depends on recording length) and start training.
4. Training runs on a Colab T4 (Colab account required); when done, the
   finished voice is imported into the voice library automatically and appears
   in the voice list.
5. **Resuming after a drop.** Training checkpoints are saved on your PC
   (`voice/train_jobs/<job>/ckpt/`). If the T4 ends (10–30 min idle, time limit,
   network failure), the app finds another account / a new T4, sets up the
   engine again and continues the same training from the last checkpoint — no
   progress lost and no action needed. The Cancel button stops everything for
   good.

---

## Colab accounts and automatic reconnection

- **Your account is yours.** VirtualLive does not contain or distribute
  accounts, tokens or emails. Sign-in uses OAuth in the browser; each added
  account has its own isolated profile (`voice/accounts/accountN`), so several
  accounts do not interfere.
- **The token is stored locally** in plaintext inside the account profile
  (`keyring_pass.cfg`). This is a deliberate trade-off for simplicity and for
  working without a system secret store; do not share the `voice/accounts`
  folder with anyone (see [SECURITY.md](SECURITY.md)).
- **Revoke or remove an account** in the Install tab → **Manage Google
  account**: **"Revoke Google access"** revokes the Google grant and clears the
  local token (the profile folder stays until you remove it); **"Remove
  account"** (after confirmation) deletes the local profile
  `voice/accounts/accountN` and switches to the next account. Voices, models
  and settings are untouched. Manual revoke:
  <https://myaccount.google.com/permissions>.
- **Google permissions: Colab only.** Sign-in requests exactly
  `https://www.googleapis.com/auth/colaboratory`,
  `https://www.googleapis.com/auth/userinfo.email` and `openid`. Google Drive
  (`drive.file` and every other Drive scope), `userinfo.profile` and
  `cloud-platform` are **not** requested and are not used by VirtualLive —
  scripts, models and voices are copied from your PC over the Colab SSH tunnel,
  and `colab drivemount`/Drive automation is never invoked. The OAuth client
  (client ID/secret) and the installed-app flow are `colab-cli`'s own
  (`colab_cli/oauth_config.json`); VirtualLive only narrows the scope list and
  uses a loopback redirect (`http://localhost:<port>/`) with PKCE and
  `prompt=consent` (no `include_granted_scopes`). More details:
  [PRIVACY.md](PRIVACY.md) → "Google permissions (Colab only)".
- **Existing accounts need one reconnect to drop old Drive access.** Tokens
  issued by earlier VirtualLive versions (and by any earlier `colab-cli`
  sign-in) carry `drive.file` plus profile/cloud scopes. Saving a shorter scope
  list does not change a grant Google already issued, so the Install tab shows
  each account's stored scopes and warns when an account still has
  Drive/legacy permissions. Click **"Reconnect Google (Colab only)"** for that
  account: VirtualLive first revokes the old grant at Google
  (`oauth2.googleapis.com/revoke`), then asks only for the three Colab scopes
  (if revocation fails, nothing is changed and the old token keeps working).
  For an account whose token is already Colab-only, revocation is skipped so a
  working token is not invalidated (the fresh sign-in simply replaces it). You
  can also revoke access at <https://myaccount.google.com/permissions> and sign
  in again.
- **Automatic reconnection (watchdog).** Colab stops T4 runtimes when idle
  (usually after 10–30 minutes) or when limits are hit. While voice is running,
  the app checks the server's `/health` and the state of the SSH tunnel and
  client every **~15 seconds**. If **3 checks in a row** fail (the server or
  tunnel is gone — not because you pressed Stop):
  1. the current tunnel is closed and the account is marked as problematic
     (temporarily excluded from selection);
  2. the app tries the other accounts and brings up a **new T4** (or switches
     to another account); in Auto mode a local server fallback is possible
     when no T4 is available;
  3. scripts, base models and the selected voice are re-uploaded to the new
     T4;
  4. the client is restarted — **without any user action**.
  If the client exits unexpectedly it is restarted (up to 8 quick restarts;
  the counter resets after a stable run).
- **The Stop button is an order.** After a manual stop or window close, automatic
  reconnection never happens.
- **A T4 may be unavailable.** Free T4s are sometimes busy (Colab returns
  503 / "no available backends"). The app says so honestly, retries, and may
  switch to local mode (in Auto).
- **Training.** If the T4 drops during training, the app reconnects to another
  account and resumes from the last checkpoint; progress lives in
  `voice/train_jobs/<job>/ckpt` on your PC. When training finishes, the voice
  appears in the voice list automatically.
- **Google Colab terms.** Using Colab is governed by Google's terms and free
  tier limits. VirtualLive does not circumvent them: it only automates the
  standard sign-in and launching of your own notebook/runtime through the
  official `colab-cli`. Do not use accounts that are not yours.

---

## Privacy and security

- The repository and builds contain **no** keys, tokens, passwords, email
  addresses, user accounts, user voices, photos/videos, models or personal
  paths.
- There is no "your" voice `rvc_voice` in the repository: the demo voice
  **Amelia** is a separate release asset (`voice-demo.zip`), and user voices
  are created locally and never uploaded anywhere.
- All user data (voices, accounts, models, cache, logs, settings) is stored
  **in the app folder on your computer**: Windows —
  `%LOCALAPPDATA%\Programs\VirtualLive`; macOS —
  `~/Applications/VirtualLive.app/Contents/Resources/app`; Linux —
  `~/.local/share/VirtualLive`.
- Google OAuth tokens are stored locally in a plaintext keyring **without
  encryption**. Protect your account/computer; if leaked, revoke access in
  [your Google account settings](https://myaccount.google.com/permissions).
  VirtualLive requests **Google Colab access only** (`colaboratory`,
  `userinfo.email`, `openid`) — no Drive, profile or cloud-platform permission.
  Old tokens that still contain Drive access are flagged in the Install tab,
  where "Reconnect Google (Colab only)" revokes the old grant and re-authorises
  with the reduced scope set. See [PRIVACY.md](PRIVACY.md) → "Google
  permissions (Colab only)".
- The app only talks to services it needs: Google Colab / Google OAuth, GitHub
  Releases (models/voices, update checks), HuggingFace and GitHub InsightFace
  (face models), vb-audio.com / existential.audio (drivers), and PyPI only
  while building the runtime.
- Local mode does not send audio/video to the cloud (apart from downloading
  models).
- The vendored Deep-Live-Cam code in `faceswap/dlc/` adds **no telemetry and no
  analytics**. Its only network use is the upstream model downloader, which
  fetches a model from HuggingFace only if that model is missing locally (models
  are normally installed by the Install tab / Colab bootstrap). The upstream
  NSFW content check is not exposed by VirtualLive.
- Details: [PRIVACY.md](PRIVACY.md) and [SECURITY.md](SECURITY.md).
- Found a vulnerability? See [SECURITY.md](SECURITY.md).

---

## Reporting bugs

Found a bug? Please open an issue on
[GitHub Issues](https://github.com/AkitaFI/VirtualLive/issues/new/choose) —
the issue templates ask for everything needed to reproduce it:

- **Version** — shown in the sidebar (`vX.Y.Z`) and in the Install tab →
  About;
- **OS** — Windows / macOS / Linux, version and architecture;
- **What you did** — the exact steps/buttons/options;
- **Expected vs actual** — what you expected and what happened (error text,
  screenshot);
- **Logs** — the relevant excerpt from `voice/logs/launcher.log`, `logs/`,
  `faceswap/logs/`, and on Windows the installer log `%TEMP%\Setup Log*.txt`;
- **Screenshots** for UI problems.

> **Never paste secrets or personal data into a public issue.** Remove OAuth
> tokens, `voice/accounts/**`, e-mail addresses, keyring files, personal
> photos/videos, other people's voices/faces or Windows user paths. If you are
> not sure whether something is sensitive, redact it first.
>
> **Security vulnerabilities** must **not** be reported in a public issue —
> use GitHub Security Advisories privately as described in
> [SECURITY.md](SECURITY.md).

Would you like to help? Look at the issue templates and the PR template
(`.github/PULL_REQUEST_TEMPLATE.md`) — they list what a good report or patch
should include. Templates live in [`.github/ISSUE_TEMPLATE/`](.github/ISSUE_TEMPLATE/):
[Bug report](.github/ISSUE_TEMPLATE/bug_report.yml) ·
[Feature request](.github/ISSUE_TEMPLATE/feature_request.yml).

---

## Platform status and honest limitations

We prefer to be straightforward:

- **Windows 10/11 x64** — the primary and **locally tested** scenario:
  installer, tabs, voice via Colab T4 and locally, face swap (photo/video/
  webcam), VB-Cable.
- **Linux x64** (Ubuntu 22.04, tar.gz and .deb) — built in CI and covered by a
  basic smoke test (module and runtime imports, archive/package structure).
  **Not tested on real hardware with PipeWire, a camera or Colab.** Rough edges
  in the virtual camera and device capture are possible.
- **macOS** (arm64 and x64) — `.app`/`.dmg` are built in CI (ad-hoc signed, not
  notarized) and only pass a basic smoke test. **Not tested on real Macs with
  BlackHole, a camera or Colab.** Gatekeeper may show a dialog on first launch
  (see "Installation → macOS").
- **Colab T4** is a free Google resource with limits and outages; T4
  availability is not guaranteed and Google may change behaviour at any time.
- **InsightFace models** (`inswapper_128.onnx`, `buffalo_l`, `gfpgan-1024.onnx`)
  are distributed by InsightFace **for non-commercial research only**. By using
  them you must comply with their license. VirtualLive does not redistribute
  these models: the app downloads them from their original sources at your
  action.
- **Deep-Live-Cam (DLC)** is **AGPL-3.0** and its **processing modules are
  vendored** in `faceswap/dlc/` (modified for VirtualLive; DLC 2.2, commit
  `70f36094eed3e32117eefe770290be22a226e3c6`). Because of this the **combined
  work is distributed under AGPL-3.0** from the version that first includes
  DLC code; the legacy "DLC look" helpers in `faceswap/dlc_look.py` are
  VirtualLive's own implementation and remain available as mask modes. See
  [THIRD_PARTY.md](THIRD_PARTY.md), [NOTICE.md](NOTICE.md) and
  [faceswap/dlc/README.md](faceswap/dlc/README.md).
- **Virtual webcam** (`pyvirtualcam`, **GPL-2.0**) is an optional component;
  on Windows it requires OBS Studio (OBS Virtual Camera), on Linux OBS or
  v4l2loopback (best effort), on macOS OBS. Without it, face swap still works
  for photos/videos and preview.
- **VB-Cable / BlackHole are not bundled** and are downloaded from the
  authors' official sites at your action (see above).
- **Lawful use.** Voice and face replacement must be lawful: do not impersonate
  others, do not use someone else's voice/face without consent, and follow
  platform rules (games, Discord, streams) and local law. You are responsible
  for how you use it.
- **Builds are not signed** (Windows SmartScreen may warn; macOS is ad-hoc).
  This is an open-source project without a paid code-signing certificate.

---

## Building from source

Clone the repository and build the runtime and packages:

```bash
git clone https://github.com/AkitaFI/VirtualLive.git
cd VirtualLive
```

**Windows** (PowerShell 7+; Rust/cargo and Inno Setup 6 required; the Python
runtime is downloaded automatically — python-build-standalone 3.11.18):

```powershell
pwsh -File packaging\windows\stage-runtime.ps1   # Python 3.11.18 + pip deps + rvc-client.exe
pwsh -File packaging\windows\build.ps1 -Clean    # dist\win\VirtualLive + VirtualLive-Setup-1.3.2.exe
```

`stage-runtime.ps1` installs dependencies in this order:
`packaging/requirements/win.txt` → `colab.txt` (with `--ignore-requires-python`
because `google-colab-cli 0.8.1` metadata requires Python ≥ 3.12 while the code
runs on 3.11) → `insightface==2.2 --no-deps` → removes CPU `onnxruntime` and
force-reinstalls `onnxruntime-directml==1.24.4`.
`build.ps1` builds the launcher `packaging/launcher-rs` (Rust, `cargo build
--release`), stages `dist\win\VirtualLive` and invokes `ISCC.exe`.

**Linux:**

```bash
sudo apt-get install -y build-essential pkg-config libasound2-dev libssl-dev \
  libportaudio2 libgl1 libglib2.0-0 libsm6 libxext6 libxrender1 libxcb1 \
  libxkbcommon0 libdbus-1-3 libegl1 libfontconfig1 libfreetype6 dpkg-dev fakeroot
bash packaging/stage-runtime-unix.sh        # runtime/python + runtime/bin/rvc-client
bash packaging/linux/build.sh --version 1.3.2 --outdir dist
```

**macOS** (Xcode Command Line Tools + Rust):

```bash
bash packaging/stage-runtime-unix.sh
bash packaging/macos/build.sh --version 1.3.2 --outdir dist   # .app, .zip, .dmg
```

**CI:** `.github/workflows/release.yml` builds Windows, Linux and macOS
(arm64 + x64) on `v*` tags or manually (`workflow_dispatch`) and attaches the
artifacts to the release. The large assets `vl-base-models.zip` and
`voice-demo.zip` are uploaded to the release separately and the workflow never
touches them.

**Running from source without packaging** (needs Python 3.11 with the
dependencies from `packaging/requirements/*.txt`; for development you can use
the already-built `runtime\python\python.exe`):

```bash
python app.py                 # normal start
python app.py --tab install   # open the Install tab
python app.py --local         # voice on the local GPU
python app.py --cloud         # Colab T4 only
python app.py --autostart     # start voice immediately
```

Repository layout and module contracts are described in
[docs/DEV_SPEC.md](docs/DEV_SPEC.md) (Russian).

---

## Troubleshooting

**"The game/Discord does not hear the converted voice"**
Make sure the output in VirtualLive is `CABLE Input (VB-Audio Virtual Cable)` /
`BlackHole 2ch` / `VirtualLive_Cable`, and the game microphone is
`CABLE Output (VB-Audio Virtual Cable)` / `BlackHole 2ch` /
`VirtualLive_Cable` (Monitor). On Windows, reboot after installing VB-Cable.
Cable status: Install tab → Drivers.

**"No free T4" / Colab 503**
Free T4s are sometimes busy. Wait, add a second Google account, or switch to
local mode (Voice tab → Local, or Auto). The watchdog retries and reconnects
by itself if the T4 goes idle while running.

**Voice stutters / high latency**
Check your connection (for Colab), close heavy apps, increase the client
buffer/target buffer, use a closer region if available, or use a local GPU.
CPU latency is expected to be higher.

**Face swap: "No face found"**
Use a front-facing, close-up, well-lit photo without heavy tilt or glasses.
Try another photo or raise the detection accuracy.

**Webcam not found / virtual camera unavailable**
Windows: install OBS Studio (OBS Virtual Camera) and check camera names; Linux:
OBS Virtual Camera or v4l2loopback (best effort); macOS: OBS. For a regular
(non-virtual) camera on Linux, make sure your user can access `/dev/video*`.

**Windows: SmartScreen warns about the installer**
The build is not signed with a certificate. Click "More info" → "Run anyway"
(or verify the SHA-256 against `SHA256SUMS.txt` from the release).

**macOS: "app is damaged" / "unidentified developer"**
The build is ad-hoc signed and not notarized. Open it via right-click → Open →
Open. If the app was copied to `~/Applications` manually and quarantine
remains: `xattr -dr com.apple.quarantine ~/Applications/VirtualLive.app`.

**Linux: the `VirtualLive_Cable` cable did not appear**
Run `scripts/linux_virtual_cable.sh` (or Install tab → Drivers), then log out
and back in or restart `pipewire`/`wireplumber`/`pipewire-pulse`
(`systemctl --user restart pipewire pipewire-pulse wireplumber`). Check:
`pactl list short sinks`.

**"colab-cli not found" / Colab sign-in error**
Make sure you use the bundled runtime (built by `stage-runtime*.ps1` /
`stage-runtime-unix.sh`) and that you signed in via Install tab → Colab
accounts. Sign-in needs a browser; the token is stored in the account profile.
If problems persist, remove the problem account and sign in again.

**Models fail to download / download interrupted**
Retry the download (resume is supported), check free disk space and access to
GitHub/HuggingFace. Manual install: `vl-base-models.zip` →
`cloud-pack/voice/` (`contentvec.onnx`, `rmvpe.onnx`, `mel_basis.npy`),
`voice-demo.zip` → `voice/voices/` (import via the tab).

**Where are the logs?**
`logs/` (shell), `voice/logs/launcher.log` (voice), `faceswap/logs/` (face
swap), `%LOCALAPPDATA%\Programs\VirtualLive\logs` on Windows. Windows installer
log: `%TEMP%\Setup Log*.txt` (`SetupLogging=yes`).

---

## License, open source, data and responsibility

**Open source.** VirtualLive is free and open-source software under the **GNU
Affero General Public License v3.0 (AGPL-3.0)** — the full source is in this
repository ([LICENSE](LICENSE), [NOTICE.md](NOTICE.md)). You may use, study,
modify and redistribute it under AGPL-3.0; derivative works and
network-deployed modified versions must stay under AGPL-3.0 and offer their
source to their users.

**No warranty.** The program is provided **“as is”, without warranty of any
kind**, express or implied, as stated in the [LICENSE](LICENSE) (AGPL-3.0
§15–16: no warranty, no liability for damages). Use it at your own risk.

**No data collection.** The maintainers **do not collect, receive, store or
transmit** any user data. There is no telemetry, no analytics, no crash
reporting, no "phone home" and no account with us. Your voice, face, photos,
videos, models, accounts and settings stay on your PC; the only outbound
traffic is what the app needs to work:

- to your **own Google Colab runtime** (over an encrypted SSH tunnel) when you
  choose Colab mode — and nowhere else;
- to the services you explicitly download from: GitHub Releases (installers,
  base models, demo voice, update checks), HuggingFace and GitHub InsightFace
  (face-swap models), vb-audio.com / existential.audio (virtual audio drivers);
- PyPI/crates.io at build time only, never by the installed app.

The SSH tunnel and the file servers it exposes bind to `127.0.0.1` on your PC;
nothing is sent to servers run by the maintainers. Details:
[PRIVACY.md](PRIVACY.md) and [SECURITY.md](SECURITY.md).

**Your responsibility.** **You are solely responsible** for how you use
VirtualLive and for everything you create or process with it. That includes
voice cloning and impersonation, face swap and deepfakes, other people's
personal data, copyright and neighbouring rights, privacy, the rules of the
platforms you use (games, Discord, streaming services, social networks) and the
laws of your country. In particular:

- do **not** use VirtualLive for fraud, impersonation, non-consensual content,
  harassment, defamation, or anything illegal;
- do **not** clone or imitate a real person's voice or face without their
  consent, and do not use it to mislead others;
- **label synthetic media** where required by law or platform rules; some
  platforms prohibit or restrict such content entirely;
- respect the licenses of the models and voices you download
  ([THIRD_PARTY.md](THIRD_PARTY.md); InsightFace face models are
  non-commercial research only).

The maintainers accept **no liability** for misuse, account bans, data loss,
damage or third-party claims arising from your use of the app. If you do not
agree with these terms, do not use VirtualLive.

---

## License and third parties

- **VirtualLive** is licensed under the **GNU Affero General Public License
  v3.0 (AGPL-3.0)** ([LICENSE](LICENSE)); see [NOTICE.md](NOTICE.md). Up to
  and including **v1.1.1** the project was published under GPL-3.0; from
  **v1.2.0**, the version that first includes vendored Deep-Live-Cam code, the
  **combined work is distributed under AGPL-3.0**. You may use, study, modify and redistribute
  it under AGPL-3.0; derivative works and network-deployed modified versions
  must remain under AGPL-3.0 and offer their source to users.
- The **vendored Deep-Live-Cam 2.2** modules in `faceswap/dlc/` are modified
  upstream code under AGPL-3.0 (Copyright © hacksider and Deep-Live-Cam
  contributors); the upstream license is kept at
  [faceswap/dlc/LICENSE](faceswap/dlc/LICENSE), and all VirtualLive changes
  are listed in [faceswap/dlc/README.md](faceswap/dlc/README.md). The
  repository stays public and the full corresponding source is available.
- Third-party components, their licenses and links are listed in
  [THIRD_PARTY.md](THIRD_PARTY.md). In short:
  - InsightFace (code — MIT; **models — non-commercial research only**);
  - RVC / ContentVec / RMVPE (MIT; models — see the original sources);
  - FFmpeg (via `imageio-ffmpeg`, LGPL/GPL depending on the build);
  - ONNX Runtime (MIT), OpenCV (Apache-2.0), NumPy/SciPy (BSD),
    CustomTkinter (MIT/CC0), Pillow (MIT-CMU), pyvirtualcam (**GPL-2.0**),
    sounddevice/soundfile (MIT/BSD), google-colab-cli (Apache-2.0);
  - **Deep-Live-Cam 2.2 (AGPL-3.0)** — vendored processing modules
    (`faceswap/dlc/`), modified; legacy mask modes live in `faceswap/dlc_look.py`
    (own implementation);
  - **VB-Cable** (donationware, not bundled), **BlackHole** (GPL-3.0, not
    bundled), **PipeWire/PulseAudio** (MIT/LGPL, system components).
- Models `contentvec.onnx`, `rmvpe.onnx`, `mel_basis.npy`, `inswapper_128.onnx`,
  `buffalo_l`, `gfpgan-1024.onnx`, as well as voices, are **not** part of the
  repository or of the VirtualLive license; they are downloaded at your action
  from their original sources (this project's GitHub Releases, HuggingFace,
  GitHub InsightFace) and are governed by their own licenses.

### Why Google Drive is not used

People sometimes ask why voices and the program are not stored on Google Drive
for quick download in Colab. Short answer: **the current app never used Google
Drive to transfer voices or the app** — there is nothing to "bring back":

- The only place Drive ever appeared was the **first import's legacy training
  notebook** (`voice/train/notebook_cell1.py`), which mounted Drive
  (`drive.mount("/content/drive")`) to back up training checkpoints and the
  finished `voice.tar`. That notebook was a leftover of the older Mimicore
  pipeline and was **removed** before the v1.0.0 release, when training moved
  to `voice/train/train_runner.py` and `train_setup.py` — it is not present in
  v1.0.0 or any later release. `voice/tools/login_helper.py` originally
  imported `colab-cli`'s `PUBLIC_SCOPES` (which included `drive.file`) in
  v1.1.0/v1.1.1; that import was removed in v1.2.0.
- **What the app does now.** Everything is transferred **directly from your PC
  to your own Colab T4 over the encrypted SSH reverse tunnel**: base models,
  voice files, server scripts, the DLC bundle, training datasets/checkpoints
  and face-swap models. On the PC side the Colab runtime pulls from a
  restricted read-only file server on `127.0.0.1:19000`
  (`voice/pc_file_server.py`, allowlist only) and can upload results/checkpoints
  to `127.0.0.1:19002` (`voice/rvc_upload_server.py`). No Drive mount, no Drive
  upload step, no Drive quota — faster, and no third-party storage of your
  voices or data. The transfer goes only over the tunnel between your PC and
  your own Colab runtime; it never touches maintainers' servers.
- **Google permissions.** Sign-in now asks only for Colab scopes
  (`openid`, `userinfo.email`, `colaboratory`) — see
  [PRIVACY.md](PRIVACY.md) → "Google permissions (Colab only)". That is why
  the Drive permission was removed: it is not used by the code and not needed
  for speed. If you want Drive for your own backups, that is outside
  VirtualLive and not required by the app.

*(The architecture picture in [How it works](#how-it-works) is older than the
app and still shows "Google Drive"; the text below it is accurate.)*

---

**Links:** [Releases](https://github.com/AkitaFI/VirtualLive/releases) ·
[Issues](https://github.com/AkitaFI/VirtualLive/issues) ·
[Русский README](README_RU.md) · [Third parties](THIRD_PARTY.md) ·
[License notice (AGPL-3.0)](NOTICE.md) · [Privacy](PRIVACY.md) ·
[Security](SECURITY.md) · [Contributing](CONTRIBUTING.md) ·
[Changelog](CHANGELOG.md)


---

## MCP: let an AI speak with your voice

The repo ships an MCP (Model Context Protocol) server so an AI client (Claude
Desktop, Cursor, DeepSeek Harness or any MCP client) can **speak through your
installed RVC voice** or convert audio files.

Tools (`mcp/virtuallive_mcp.py`, standard library only):

- `list_voices` — installed voices;
- `voice_status` — local engine/model readiness;
- `convert_audio` — convert WAV/MP3/… to a chosen voice locally
  (DirectML/CUDA/CoreML/CPU, no Colab);
- `speak` — text → TTS (Windows SAPI / macOS `say` / Linux `espeak-ng`) →
  RVC voice → WAV/MP3, optionally played;
- `set_default_voice` — pick the default voice.

Connect it (Claude Desktop / Cursor example; full guide in
[mcp/README.md](mcp/README.md)):

```json
{
  "mcpServers": {
    "virtuallive": {
      "command": "C:\\Users\\<you>\\AppData\\Local\\Programs\\VirtualLive\\runtime\\python\\python.exe",
      "args": ["C:\\Users\\<you>\\AppData\\Local\\Programs\\VirtualLive\\mcp\\virtuallive_mcp.py"],
      "env": { "VL_ROOT": "C:\\Users\\<you>\\AppData\\Local\\Programs\\VirtualLive" }
    }
  }
}
```

Then just ask: "Speak this with my voice: Hello! This is my new voice" — the AI
calls `speak` and returns an audio file.

> The MCP server runs **locally**: text and audio never leave your machine except
> through your own AI client. Voice models are installed by you; consent and
> licensing for each voice are your responsibility.

