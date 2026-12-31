# Third-party components, models and licenses

VirtualLive itself is licensed under **GNU GPL v3.0** ([LICENSE](LICENSE)).
It is built on, bundles, downloads or interacts with the components below.
Nothing here changes the license of VirtualLive; each component remains under
its own license, and each model/asset is governed by its own terms.

> **Short version for users**
> - The **application code** in this repository is GPL-3.0.
> - **InsightFace face models** (`inswapper_128.onnx`, `buffalo_l`, `gfpgan`)
>   are **non-commercial research** models. Do not use them commercially
>   without a license from InsightFace.
> - **VB-Cable**, **BlackHole** and the **RVC base models / demo voice** are
>   **not** part of the repository or installers; they are downloaded from
>   their authors' official sites or from this project's GitHub Releases.
> - **Deep-Live-Cam (AGPL-3.0)** was used only as a behavioural reference for
>   the "DLC look"; its code is **not** included.
> - **pyvirtualcam (GPL-2.0)** is an optional bundled Python library used for
>   the virtual camera; it is GPL-2.0, which is compatible with GPL-3.0.

---

## 1. Bundled in the application / runtime

These are shipped in the installers (Windows), tarball/deb (Linux) and
`.app`/`.dmg` (macOS), either as source files or installed into the bundled
Python runtime.

### 1.1 Virtual audio / video drivers (NOT bundled — downloaded at install time)

| Component | Role | License | Origin | Distribution |
|---|---|---|---|---|
| **VB-Audio Virtual Cable** (VB-Cable) | Windows virtual audio cable (`CABLE Input` / `CABLE Output`) | Proprietary **donationware**; author's EULA: *"It is not allowed to integrate the VB-CABLE package in another software installation procedure without Author agreement."* Distribution allowed **as is**, mentioning origin www.vb-cable.com and that VB-Cable is donationware. | Vincent Burel / VB-Audio — <https://vb-audio.com/Cable/> · <https://vb-audio.com/Services/licensing.htm> | **NOT bundled.** Downloaded from `https://download.vb-audio.com/Download_CABLE/VBCABLE_Driver_Pack45.zip` by the Windows installer (if not already installed) and by the in-app Install tab → Drivers; the author's own `VBCABLE_Setup_x64.exe` is executed. |
| **BlackHole 2ch** | macOS virtual audio loopback driver | **GPL-3.0** (source code); official binaries/installer © Existential Audio Inc., all rights reserved; **name/logo/branding are trademarks** of Existential Audio Inc. and may not be used for modified/unofficial builds without permission. | Existential Audio — <https://existential.audio/blackhole/> · <https://github.com/ExistentialAudio/BlackHole> | **NOT bundled.** Downloaded from `https://existential.audio/downloads/BlackHole2ch-0.7.1.pkg` and installed with `installer` (admin) from the in-app Install tab → Drivers on macOS. |
| **PipeWire / PulseAudio** (`module-null-sink`) | Linux virtual audio cable `VirtualLive_Cable` | PipeWire: **MIT**; PulseAudio: **LGPL-2.1+** (system components, not bundled) | <https://pipewire.org> · <https://www.freedesktop.org/wiki/Software/PulseAudio/> | **Not bundled** — the user's system services. VirtualLive only writes a per-user null-sink config (`~/.config/pipewire/pipewire.conf.d/50-virtuallive.conf`) and a PulseAudio autostart fallback; `scripts/linux_virtual_cable.sh` does the same. |
| **OBS Studio / OBS Virtual Camera** | Source of the virtual camera on Windows/macOS/Linux | **GPL-2.0** (system component, not bundled) | <https://obsproject.com> | **Not bundled.** Optional external prerequisite for the virtual webcam feature; the app only talks to the OBS Virtual Camera device through `pyvirtualcam`. On Linux, `v4l2loopback` (GPL-2.0, kernel module) is an alternative, also not bundled. |

### 1.2 Python runtime and libraries (bundled into the runtime)

The runtime is **python-build-standalone** Python 3.11.18 (tag `20261215`),
downloaded at build time from
<https://github.com/astral-sh/python-build-standalone/releases/tag/20261215>.
The build includes **CPython 3.11** (PSF License 2.0), **OpenSSL 3.5**
(Apache-2.0), **SQLite** (public domain), **Tcl/Tk 8.6** (BSD-style), **pip**
(MIT) and their transitive dependencies as shipped by that distribution.
python-build-standalone's own packaging/build scripts are MPL-2.0.

Pinned packages (see `packaging/requirements/*.txt`; verified for CPython 3.11
on Windows x64, Linux x86_64 and macOS arm64/x86_64):

| Package | Version | License | Notes / origin |
|---|---|---|---|
| customtkinter | 6.0.0 | **MIT** (PyPI metadata also lists CC0-1.0 for assets) | Tom Schimansky — <https://github.com/TomSchimansky/CustomTkinter> |
| darkdetect | 0.8.0 | **BSD-3-Clause** | dependency of customtkinter |
| Pillow | 13.0.0 | **MIT-CMU** (HPND) | <https://python-pillow.org> |
| numpy | 2.4.6 | **BSD-3-Clause** (+ 0BSD/MIT/CC0 parts) | <https://numpy.org> |
| scipy | 1.17.1 | **BSD-3-Clause** (bundles OpenBLAS BSD-3, LAPACK BSD-3, GCC runtime GPL-3.0-with-exception, libquadmath LGPL-2.1+) | <https://scipy.org> |
| sounddevice | 0.5.6 | **MIT** | PortAudio (MIT) is bundled in the wheel; <https://python-sounddevice.readthedocs.io> |
| soundfile | 0.14.0 | **BSD-3-Clause** | bundles libsndfile (**LGPL-2.1+**); <https://github.com/bastibe/python-soundfile> |
| requests | 2.34.2 | **Apache-2.0** | <https://requests.readthedocs.io> |
| imageio-ffmpeg | 0.8.2 | **BSD-2-Clause** (wrapper); bundles an **FFmpeg** binary (LGPL-2.1+ / GPL depending on build; see §2.2) | <https://github.com/imageio/imageio-ffmpeg> |
| ImageIO | 2.39.0 | **BSD-2-Clause** | dependency of scikit-image |
| pyvirtualcam | 0.15.0 | **GPL-2.0** | <https://github.com/letmaik/pyvirtualcam> — optional virtual camera support. GPL-2.0 is compatible with VirtualLive's GPL-3.0. |
| cv2-enumerate-cameras | 1.4.0 | **MIT** | <https://github.com/letmaik/cv2-enumerate-cameras>; on macOS pulls `pyobjc-framework-AVFoundation` (MIT) |
| opencv-python-headless | 5.1.0.95 (Win/Linux) / 4.14.0.94 (macOS) | **Apache-2.0** (OpenCV); wrapper MIT | <https://github.com/opencv/opencv-python>; headless = no Qt/GUI, OpenCV itself is BSD-3/Apache-2.0 |
| insightface | 2.2 | **MIT** (code) | <https://github.com/deepinsight/insightface>; **models are non-commercial** — see §2.1. Installed with `--no-deps` so its `opencv-python` / `onnxruntime` requirements do not conflict with our pinned `opencv-python-headless` and `onnxruntime-directml`/`onnxruntime`. |
| onnx | 1.24.0 | **Apache-2.0** | <https://onnx.ai>; dependency of insightface |
| scikit-image | 0.26.0 | **BSD-3-Clause** | <https://scikit-image.org>; dependency of insightface (pulls imageio, tifffile, lazy_loader, networkx, etc. — all BSD) |
| tqdm | 4.70.2 | **MIT / MPL-2.0** (dual) | <https://tqdm.github.io> |
| onnxruntime-directml | 1.24.4 | **MIT** | <https://onnxruntime.ai> — Windows local GPU inference via DirectML (Microsoft DirectML runtime included in the wheel, subject to Microsoft's terms) |
| onnxruntime | 1.23.2 | **MIT** | <https://onnxruntime.ai> — Linux/macOS local inference (CPU; optional CUDA/CoreML if a matching build is installed manually) |
| google-colab-cli | 0.8.1 | **Apache-2.0** | <https://github.com/googlecolab/google-colab-cli> — not affiliated with Google; metadata declares Python ≥ 3.12, installed with `--ignore-requires-python` (pure-Python, verified importable on 3.11) |
| keyring | 25.7.0 | **MIT** | <https://github.com/jaraco/keyring> |
| keyrings.alt | 5.0.2 | **MIT** | <https://github.com/jaraco/keyrings.alt> — plaintext file backend (`keyrings.alt.file.PlaintextKeyring`) used for the per-account OAuth token |
| google-auth | 2.63.7 | **Apache-2.0** | <https://github.com/googleapis/google-auth-library-python> |
| google-auth-oauthlib | 1.6.0 | **Apache-2.0** | <https://github.com/googleapis/google-auth-library-python-oauthlib> |
| requests-oauthlib | 2.0.0 | **ISC** | dependency of google-auth-oauthlib |
| cryptography | 48.0.1 (macOS pin) / 51.0.1 (otherwise) | **Apache-2.0 OR BSD-3-Clause** | <https://github.com/pyca/cryptography>; 48.0.1 is the last release with universal2 macOS wheels for Intel Macs |
| rpds-py | 2026.9.1 | **MIT** | pinned because 2026.12.2 ships cp312+ wheels only |
| typer | 0.32.0 | **MIT** | dependency of google-colab-cli |
| rich, pydantic, pygments, click, nbformat, jupyter-kernel-client, prompt-toolkit, websocket-client, html2text, filelock, … | transitive pins | MIT / BSD / Apache-2.0 | Dependencies of google-colab-cli; full resolved set is recorded in the CI logs (`pip freeze` on the runtime) |
| pywin32-ctypes | 0.2.3 (Windows) | **BSD-3-Clause** | keyring dependency on Windows |
| SecretStorage, jeepney | 3.5.0 / 0.9.0 (Linux) | **BSD-3-Clause** / **MIT** | keyring dependencies on Linux |
| pyobjc-framework-AVFoundation | 13.1 (macOS) | **MIT** | <https://pyobjc.readthedocs.io> — camera enumeration on macOS |

Transitive Python dependencies are installed from PyPI wheels by pip at build
time; their licenses are recorded in each wheel's `*.dist-info/METADATA`
(most are MIT/BSD/Apache-2.0; a few are LGPL/MPL as noted above). The exact
resolved versions are whatever `pip install -r packaging/requirements/*.txt`
selects for CPython 3.11; the runtime `Lib/site-packages/*.dist-info` folders
in a build contain the full license texts.

### 1.3 Rust components (built from source in this repository)

| Component | Role | License | Notes |
|---|---|---|---|
| `voice/rvc-client-rs` (`rvc-client`) | Low-latency streaming audio client (mic → RVC server → virtual cable) | **Part of VirtualLive — GPL-3.0** | Dependencies (Cargo.lock): `cpal` 0.15 (Apache-2.0/MIT), `ureq` 2.x (Apache-2.0/MIT), `serde_json` (Apache-2.0/MIT), `ctrlc` (MIT/Apache-2.0), plus transitive crates. Rust crates are MIT/Apache-2.0 unless noted in their own `Cargo.toml`; `Cargo.lock` and `cargo metadata` in a build record exact versions. |
| `packaging/launcher-rs` (`VirtualLive.exe`) | Tiny Windows launcher: starts `runtime\python\pythonw.exe app.py`; embeds the app icon | **Part of VirtualLive — GPL-3.0** | Build-time only: `winresource` 0.1 (MIT) for embedding the icon/manifest. No runtime dependencies. |

---

## 2. Downloaded models and voices (NOT in the repository or installers)

### 2.1 InsightFace face-swap models — **non-commercial research only**

The InsightFace Model Zoo states: **"ALL models are available for
non-commercial research purposes only."**
(<https://github.com/deepinsight/insightface/tree/master/model_zoo>).
The InsightFace **code** is MIT, but the **models** have separate terms.

| File | Origin | License / terms |
|---|---|---|
| `buffalo_l.zip` (detection, recognition, landmarks; extracted to `faceswap/models/buffalo_l/`) | InsightFace model zoo release — <https://github.com/deepinsight/insightface/releases/tag/model-zoo> | **Non-commercial research only** (InsightFace model license) |
| `inswapper_128.onnx` | HuggingFace `hacksider/deep-live-cam` — <https://huggingface.co/hacksider/deep-live-cam> | InsightFace **inswapper** — **non-commercial research only**; redistribution not granted by VirtualLive |
| `gfpgan-1024.onnx` (optional face enhancer) | HuggingFace `hacksider/deep-live-cam` (GFPGAN v1.4 ONNX export) | GFPGAN code: **Apache-2.0** (Tencent ARC); upstream FFHQ/face-restoration weights have their own **non-commercial** restrictions — treat as research/non-commercial |

VirtualLive **does not bundle or redistribute** these files. The Install tab
downloads them at the user's explicit action from the URLs above. **If you use
VirtualLive commercially (or in a monetized stream/product), you must obtain
appropriate licenses from the rights holders for these models.**

### 2.2 Voice models

| File / asset | Origin | License / terms |
|---|---|---|
| `contentvec.onnx` (base voice encoder) | ContentVec — <https://github.com/auspicious3000/contentvec> (repo **MIT**; pretrained model terms: see repo/paper, research use) | Repo MIT; model card/pretrained weights as published by the authors. Distributed to users via this project's release asset `vl-base-models.zip`. |
| `rmvpe.onnx` (pitch estimator) | RMVPE — <https://github.com/yxlllc/RMVPE> (repo has **no explicit license file**; RVC ecosystem treats it as MIT-compatible; pretrained weights by the authors) | See original repository; no warranty. Distributed via `vl-base-models.zip`. |
| `mel_basis.npy` | Derived mel filterbank (generated from standard RVC/audio DSP parameters) | Part of VirtualLive's build (GPL-3.0); no third-party weights. Distributed via `vl-base-models.zip`. |
| `voice-demo.zip` — demo voice "Amelia" | Trained by the VirtualLive authors with the RVC v2 pipeline | Released as part of VirtualLive under **GPL-3.0** (it is a generated model, not a third-party asset). Downloadable from the release; **no user voices are published.** |
| User-trained / imported voices | Created by the user | User's responsibility; not part of the repository or releases. |
| **RVC (Retrieval-based Voice Conversion WebUI)** | <https://github.com/RVC-Project/Retrieval-based-Voice-Conversion-WebUI> | **MIT** (Copyright © 2023 liujing04, 源文雨, Ftps). VirtualLive does not bundle the RVC training WebUI; training scripts in `voice/train/` are independently written/adapted notebooks that run on Colab. |

`vl-base-models.zip` and `voice-demo.zip` are release assets of
<https://github.com/AkitaFI/VirtualLive/releases/tag/v1.0.0>, uploaded by the
maintainers. They are **not** in git and not inside the installers.

### 2.3 FFmpeg

The `imageio-ffmpeg` wheel bundles an **FFmpeg** executable
(<https://ffmpeg.org>). FFmpeg is licensed under **LGPL-2.1+** or **GPL-2.0+**
depending on the build options; `imageio-ffmpeg`'s prebuilt binaries are
typically GPL-enabled builds. FFmpeg is invoked as a separate process
(`ffmpeg`/`ffprobe`) for video muxing and audio extraction. Because
VirtualLive is GPL-3.0, distributing it together with a GPL FFmpeg binary is
license-compatible; if you reuse the runtime for a non-GPL project, review
FFmpeg's terms yourself.

---

## 3. Reference-only projects (no code included)

| Project | License | Relationship |
|---|---|---|
| **Deep-Live-Cam (DLC)** — <https://github.com/hacksider/Deep-Live-Cam> | **AGPL-3.0** (Copyright © hacksider) | **No code is copied.** The "DLC look" features in `faceswap/dlc_look.py` (soft DLC mask, forehead/mouth masks, Poisson blending, opacity, sharpness, colour matching, frame interpolation) are an **independent implementation of equivalent algorithms** written for VirtualLive. DLC was used only as a behavioural/visual reference. |
| **RVC WebUI** | MIT | Training notebooks in `voice/train/` are written for this project; the RVC inference engine here is an independent ONNX implementation (`voice/rvc_onnx.py`). No RVC WebUI code is bundled. |
| **InsightFace Python package** | MIT | Installed from PyPI (`insightface==2.2`); used as a library (FaceAnalysis, inswapper model zoo, ArcFace). |
| **Mimicore / other RVC tooling** | — | Not bundled; VirtualLive only imports standard RVC/Mimicore `.zip` export layouts. |

---

## 4. Services and external content

| Service | Purpose | Terms |
|---|---|---|
| **Google Colab / Google OAuth** | Free T4 GPU runtime; OAuth sign-in for the user's own Google account | Google Terms of Service, Google APIs Terms, Colab usage limits. VirtualLive is not affiliated with Google; it uses the public `colab-cli` (<https://github.com/googlecolab/google-colab-cli>) and user's own account. |
| **GitHub Releases** | Distribution of installers, `vl-base-models.zip`, `voice-demo.zip`, `SHA256SUMS.txt` | GitHub Terms of Service |
| **HuggingFace (`hacksider/deep-live-cam`)** | Download of `inswapper_128.onnx`, `gfpgan-1024.onnx` at the user's action | HuggingFace Terms; model licenses as in §2.1 |
| **vb-audio.com / download.vb-audio.com** | Official VB-Cable package | VB-Audio EULA (donationware, no integration without agreement) — see §1.1 |
| **existential.audio** | Official BlackHole 2ch installer | Existential Audio license / GPL-3.0 for source — see §1.1 |
| **PyPI** | Python packages at build time only | Package licenses as listed in §1.2 |
| **crates.io** | Rust crates at build time only | Crate licenses as listed in §1.3 |

---

## 5. Notes on compatibility and obligations

- **VirtualLive (GPL-3.0) + GPL-2.0 components** (`pyvirtualcam`, BlackHole
  source, OBS): GPL-2.0 is compatible with GPL-3.0 for combined distribution;
  the combined work is distributed under GPL-3.0.
- **AGPL-3.0 (DLC, and potentially other tools)** is **not** compatible with
  bundling into a GPL-3.0 work unless the whole combined work is AGPL-3.0.
  For this reason VirtualLive contains **no DLC code** and no DLC assets.
- **Non-commercial InsightFace models** are downloaded separately by the user
  and are not part of VirtualLive's GPL-3.0 distribution. VirtualLive's GPL
  license does not grant any rights to those models. Commercial use of
  `inswapper`/`buffalo_l`/`gfpgan` requires a separate license from the rights
  holders.
- **Trademarks:** "VB-Cable", "VB-Audio", "BlackHole", "OBS", "Google Colab",
  "InsightFace", "Deep-Live-Cam", "RVC", "FFmpeg", "PyTorch", "ONNX" are the
  property of their respective owners. VirtualLive is not affiliated with or
  endorsed by them.
- **Donationware:** VB-Cable is donationware; if you find it useful, support
  its author at <https://vb-audio.com/Cable/>. BlackHole is free/GPL-3.0 —
  consider supporting Existential Audio at <https://existential.audio>.

If you believe a component is listed incorrectly or a license is missing,
please open an issue or email the maintainers (see [SECURITY.md](SECURITY.md)
for private contact) — we will correct it.
