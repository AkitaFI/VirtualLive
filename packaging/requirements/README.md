# Runtime requirements — pins, verification and build order

`packaging/requirements/*.txt` are the **source of truth** for the Python
runtime that is bundled into every VirtualLive build (Windows installer, Linux
tar.gz/deb, macOS app/dmg). They are installed into a **python-build-standalone
3.11.18** runtime (tag `20261215`, `install_only` archives) by:

- `packaging/windows/stage-runtime.ps1` (Windows)
- `packaging/stage-runtime-unix.sh` (Linux x86_64, macOS arm64/x86_64)

They supersede `faceswap/requirements.txt` for packaged builds (that file is
kept for developers who want a standalone faceswap venv on Windows).

## Files and install order

| File | Purpose |
|---|---|
| `base.txt` | OS-independent packages: GUI, numerics/DSP, audio I/O, video/ffmpeg, camera helpers, InsightFace's Python dependencies. |
| `win.txt` | `-r base.txt` + `onnxruntime-directml==1.24.4` + `opencv-python-headless==5.1.0.95`. |
| `linux.txt` | `-r base.txt` + `onnxruntime==1.23.2` + `opencv-python-headless==5.1.0.95`. |
| `mac.txt` | `-r base.txt` + `onnxruntime==1.23.2` + `opencv-python-headless==4.14.0.94` + `pyobjc-framework-AVFoundation==13.1` + `cryptography==48.0.1`. |
| `colab.txt` | Google Colab CLI + OAuth/keyring stack. **Must be installed with `--ignore-requires-python`** (see below). |

**Install order matters.** `insightface==2.2` declares `opencv-python` and
`onnxruntime` as requirements; installing it normally would pull the CPU
`onnxruntime` next to `onnxruntime-directml` (the CPU package shadows the
DirectML provider) and the GUI `opencv-python` next to the headless build.
Therefore the build scripts run:

```bash
pip install -r base.txt -r <os>.txt
pip install --ignore-requires-python -r colab.txt
pip install --no-deps insightface==2.2
# Windows only: make sure plain onnxruntime is gone, then force DML:
pip uninstall -y onnxruntime
pip install --force-reinstall --no-deps onnxruntime-directml==1.24.4
```

(after `base.txt` / `<os>.txt` the Windows script also uninstalls any
`onnxruntime` that a transitive dependency might have pulled, and
force-reinstalls `onnxruntime-directml`.)

### Why `--ignore-requires-python` for `google-colab-cli`

`google-colab-cli==0.8.1` metadata declares `Requires-Python: >=3.12`, while
the bundled runtime is Python **3.11.18** (chosen because all pinned native
wheels have stable cp311 builds). The package is **pure Python**
(`py3-none-any`); its code compiles with the 3.11 parser (no 3.12-only syntax
such as type-parameter syntax, `itertools.batched`, `typing.override`, …) and
imports/runs on 3.11. Verified on Windows with a real python-build-standalone
3.11.18 runtime:

```
python -m pip install --ignore-requires-python -r packaging/requirements/colab.txt   -> exit 0
python -c "import colab_cli, colab_cli.cli, keyring, keyrings.alt, google_auth_oauthlib"  -> OK
Scripts\colab.exe --help                                                            -> exit 0
```

If `google-colab-cli` is ever upgraded, re-check this exception; an alternative
is to move the runtime to Python 3.12+ (requires re-verifying all wheels).

### `rpds-py` pin

`jsonschema==4.26.0` (a `nbformat` → `jupyter-kernel-client` →
`google-colab-cli` dependency) requires `rpds-py>=0.25.0`. The current
`rpds-py 2026.12.2` ships **cp312+ wheels only**, so pip would build it from
source on 3.11. `colab.txt` pins **`rpds-py==2026.9.1`**, the last release with
cp311 wheels for Windows, Linux and both macOS architectures.

### macOS specifics

- `onnxruntime 1.23.2` is the last release with cp311 wheels for **both**
  macOS arm64 and x86_64 (`1.24+` dropped Intel macOS).
- `opencv-python-headless 5.1.0.95` ships macOS 15+ wheels only
  (`macosx_15_0_*`), which would fail on the `macos-14` arm64 runner. macOS
  therefore pins **`4.14.0.94`** (`macosx_13_0_arm64`, `macosx_14_0_x86_64`).
  Windows/Linux stay on 5.1.0.95.
- `cryptography`: 49.0.0+ ship **arm64-only** macOS wheels; 48.0.1 is the last
  with `universal2` (`macosx_10_9_universal2`) so Intel Macs get a wheel.
  google-auth requires `cryptography>=38.0.3` on Python < 3.14. `mac.txt` pins
  48.0.1 for `sys_platform == "darwin"`; other platforms resolve the latest
  51.0.1.
- `cv2-enumerate-cameras` depends on `pyobjc-framework-AVFoundation` only on
  Darwin; pinned 13.1 (cp311 universal2 wheels exist).
- `sounddevice`/`soundfile` bundle PortAudio/libsndfile in their macOS wheels;
  `imageio-ffmpeg 0.8.2` has `macosx_10_13_x86_64` and `macosx_12_0_arm64`
  wheels.

### Linux specifics

- `onnxruntime 1.23.2` has `manylinux_2_27/2_28_x86_64` cp311 wheels (glibc
  ≥ 2.28, matching Ubuntu 22.04+).
- `opencv-python-headless 5.1.0.95` has `manylinux2014` / `manylinux_2_28`
  x86_64 wheels; `pyvirtualcam 0.15.0` has `manylinux2014_x86_64` cp311;
  `imageio-ffmpeg 0.8.2` and `soundfile 0.14.0` have `manylinux_2_28_x86_64`
  wheels.
- Runtime libs needed at **build** time: `libasound2-dev` + `pkg-config`
  (for the Rust `cpal` crate) and `build-essential`; at **run** time:
  `libasound2`, `libportaudio2`, `libgl1`, `libglib2.0-0`, `libsm6`,
  `libxext6`, `libxrender1`, `libxcb1`, `libxkbcommon0`, `libdbus-1-3`,
  `libegl1`, `libfontconfig1`, `libfreetype6`, `libgomp1`, `libstdc++6`
  (also listed in the `.deb` `Depends`).

### Windows specifics

- `onnxruntime-directml==1.24.4` (cp311 win_amd64) provides
  `DmlExecutionProvider` + `CPUExecutionProvider`; verified:
  `ort.get_available_providers() == ['DmlExecutionProvider', 'CPUExecutionProvider']`.
- `opencv-python-headless 5.1.0.95` (`cp37-abi3-win_amd64`).
- `pyvirtualcam 0.15.0` (`cp311 win_amd64`), `cv2-enumerate-cameras 1.4.0`
  (`cp310-abi3 win_amd64`), `imageio-ffmpeg 0.8.2` (`py3-none-win_amd64`),
  `sounddevice`/`soundfile` (pure Python + bundled DLLs),
  `insightface 2.2` (`py3-none-any`).
- The bundled python-build-standalone includes Tcl/Tk 8.6 and the VC++ runtime
  DLLs (`vcruntime140.dll`, `vcruntime140_1.dll`) — no separate Tk or VC
  redistributable is required.

## Verification evidence

### 1. Native Windows install into a clean python-build-standalone 3.11.18 runtime

Performed on this machine (not in the repo): `_pbs_win\python` copied to
`_vl_build\pywin_test`, then:

```powershell
$py = _vl_build\pywin_test\python.exe
& $py -m pip install --no-cache-dir -r packaging\requirements\win.txt                     # exit 0
& $py -m pip install --no-cache-dir --ignore-requires-python -r packaging\requirements\colab.txt  # exit 0
& $py -m pip install --no-cache-dir --no-deps insightface==2.2                            # exit 0
& $py -m pip uninstall -y onnxruntime                                                     # (not installed) exit 0
& $py -m pip install --force-reinstall --no-deps onnxruntime-directml==1.24.4             # exit 0
```

Resulting imports (all OK):

```
customtkinter 6.0.0, PIL 13.0.0, numpy 2.4.6, scipy 1.17.1, sounddevice 0.5.6,
soundfile 0.14.0, requests 2.34.2, insightface 2.2, cv2 5.1.0,
imageio_ffmpeg 0.8.2, pyvirtualcam 0.15.0, cv2_enumerate_cameras 1.4.0,
onnxruntime 1.24.4 (['DmlExecutionProvider', 'CPUExecutionProvider']),
onnx 1.24.0, skimage 0.26.0, tqdm 4.70.2, keyring 25.7.0, keyrings.alt 5.0.2,
google_auth_oauthlib 1.6.0, colab_cli 0.8.1
```

`colab.exe --help` exits 0; `vl/smoke_shell.py` (headless Install tab smoke)
prints `INSTALL_TAB_SMOKE_OK` with this runtime.

Verified resolved set for Windows (`pip freeze`): customtkinter 6.0.0,
darkdetect 0.8.0, pillow 13.0.0, numpy 2.4.6, scipy 1.17.1, sounddevice 0.5.6,
soundfile 0.14.0, requests 2.34.2, ImageIO 2.39.0, imageio-ffmpeg 0.8.2,
pyvirtualcam 0.15.0, cv2-enumerate-cameras 1.4.0, opencv-python-headless
5.1.0.95, insightface 2.2, onnx 1.24.0, onnxruntime-directml 1.24.4,
scikit-image 0.26.0, tqdm 4.70.2, google-colab-cli 0.8.1, google-auth 2.63.7,
google-auth-oauthlib 1.6.0, keyring 25.7.0, keyrings.alt 5.0.2, rpds-py
2026.9.1, jsonschema 4.26.0, referencing 0.37.0, typer 0.32.0, pydantic 2.14.4,
rich 15.0.0, nbformat 5.11.1, jupyter-kernel-client 0.9.0, psutil 7.2.2,
cryptography 51.0.1, pywin32-ctypes 0.2.3, plus their transitive deps.

### 2. Cross-platform resolver check (Linux x86_64, macOS arm64, macOS x86_64)

pip 26.3.1 was run with `--dry-run --ignore-installed --only-binary=:all:
--python-version 3.11 --implementation cp --abi cp311 --ignore-requires-python`
against the combined requirement files (base + OS + colab), using the target
platform tags of each OS. **Every requirement resolved to a binary wheel — no
source builds.** Highlights:

| Platform | onnxruntime | opencv-headless | pyvirtualcam | insightface | colab-cli | other native wheels |
|---|---|---|---|---|---|---|
| Windows x64 | onnxruntime-directml 1.24.4 | 5.1.0.95 | 0.15.0 (cp311 win_amd64) | 2.2 (any) | 0.8.1 (any) | numpy 2.4.6, scipy 1.17.1, Pillow 13.0.0, imageio-ffmpeg 0.8.2, cv2-enumerate-cameras 1.4.0 (abi3), onnx 1.24.0, scikit-image 0.26.0, rpds-py 2026.9.1, cryptography 51.0.1, pywin32-ctypes 0.2.3, psutil 7.2.2 |
| Linux x86_64 | 1.23.2 (manylinux_2_27/2_28) | 5.1.0.95 (manylinux2014/2_28) | 0.15.0 (manylinux2014_x86_64) | 2.2 | 0.8.1 | numpy 2.4.6, scipy 1.17.1, Pillow 13.0.0, imageio-ffmpeg 0.8.2, onnx 1.24.0, scikit-image 0.26.0, rpds-py 2026.9.1, cryptography 51.0.1, SecretStorage 3.5.0, jeepney 0.9.0, psutil 7.2.2 |
| macOS arm64 | 1.23.2 (macosx_13_0_arm64) | 4.14.0.94 (macosx_13_0_arm64) | 0.15.0 (macosx_11_0_arm64) | 2.2 | 0.8.1 | numpy 2.4.6, scipy 1.17.1, Pillow 13.0.0, imageio-ffmpeg 0.8.2 (macosx_12_0_arm64), pyobjc-framework-AVFoundation 13.1 (universal2), cryptography 48.0.1 (universal2), onnx 1.24.0 (universal2), scikit-image 0.26.0, rpds-py 2026.9.1, psutil 7.2.2 (abi3) |
| macOS x86_64 | 1.23.2 (macosx_13_0_x86_64) | 4.14.0.94 (macosx_14_0_x86_64) | 0.15.0 (macosx_10_9_x86_64) | 2.2 | 0.8.1 | same as arm64; all wheels have x86_64/universal2 variants |

Command used for Linux (the other two are identical with their platform tags):

```bash
python -m pip install --dry-run --ignore-installed --only-binary=:all: \
  --python-version 3.11 --implementation cp --abi cp311 --ignore-requires-python \
  --platform manylinux_2_28_x86_64 --platform manylinux2014_x86_64 --platform manylinux_2_17_x86_64 \
  -r packaging/requirements/linux.txt -r packaging/requirements/colab.txt
```

For macOS the tag list must include the older `universal2` /
`macosx_10_9_*` tags (those are what `cryptography 48.0.1`, `pyobjc 13.1` and
`onnx 1.24.0` ship).

**Caveat:** the cross-platform check proves that suitable wheels exist and that
the resolution succeeds; it is not a substitute for installing on real
Linux/macOS runners. The CI workflow runs the actual installs and an import
self-check on `ubuntu-22.04`, `macos-14` and `macos-15-intel` before building
packages.

### 3. Python 3.11 compatibility of `colab_cli`

- `python -m compileall` on the extracted `google_colab_cli-0.8.1` wheel with
  CPython 3.11: **exit 0**.
- Real import + `colab --help` on the Windows 3.11.18 runtime: **exit 0**.

## Updating pins

1. Change the version in the relevant `.txt`.
2. Re-run the cross-platform dry-run above (must resolve with
   `--only-binary=:all:`).
3. Re-run `stage-runtime.ps1` / `stage-runtime-unix.sh` and the import check.
4. Update this file's tables and the "Resolved set" evidence.
