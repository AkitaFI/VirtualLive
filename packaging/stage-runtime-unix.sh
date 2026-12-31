#!/usr/bin/env bash
# VirtualLive — prepare the bundled runtime on Linux and macOS (CI and local builds).
#
# Creates <repo>/runtime:
#   runtime/python/...            Python 3.11.18 (python-build-standalone 20261215, install_only)
#   runtime/bin/rvc-client        Rust RVC streaming client (mic -> RVC server -> virtual cable)
#
# Steps:
#   1. download + extract the python-build-standalone archive for this OS/arch
#   2. pip install: base.txt + OS.txt + colab.txt (--ignore-requires-python) + insightface (--no-deps)
#   3. cargo build --release in voice/rvc-client-rs, copy binary to runtime/bin/
#   4. import self-check (colab_cli, insightface, cv2, onnxruntime, keyring, customtkinter, ...)
#
# Linux build prerequisites: curl, tar, gcc/pkg-config + libasound2-dev (for cpal), cargo (rustup).
# macOS build prerequisites: Xcode Command Line Tools, cargo (rustup).
#
# Usage:
#   bash packaging/stage-runtime-unix.sh [--repo DIR] [--runtime-dir DIR] [--skip-pip] [--skip-rvc]
#
# On Linux the CI installs libasound2-dev pkg-config before calling this.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUNTIME_DIR="$REPO/runtime"
SKIP_PIP=0
SKIP_RVC=0
PBS_TAG="20261215"
PY_VER="3.11.18"

while [ $# -gt 0 ]; do
    case "$1" in
        --repo) shift; REPO="$(cd "${1:?}" && pwd)";;
        --runtime-dir) shift; RUNTIME_DIR="${1:?}";;
        --skip-pip) SKIP_PIP=1;;
        --skip-rvc) SKIP_RVC=1;;
        -h|--help) sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; exit 0;;
        *) echo "Unknown option: $1" >&2; exit 2;;
    esac
    shift
done

say() { printf '==> %s\n' "$*"; }
die() { echo "ERROR: $*" >&2; exit 1; }

OS="$(uname -s)"
ARCH="$(uname -m)"
case "$OS-$ARCH" in
    Linux-x86_64)   PBS_TARGET="x86_64-unknown-linux-gnu"; PYDIR="runtime/python"; RVC_OUT="rvc-client"; REQ_OS="linux.txt" ;;
    Darwin-arm64)   PBS_TARGET="aarch64-apple-darwin";     PYDIR="runtime/python"; RVC_OUT="rvc-client"; REQ_OS="mac.txt" ;;
    Darwin-x86_64)  PBS_TARGET="x86_64-apple-darwin";      PYDIR="runtime/python"; RVC_OUT="rvc-client"; REQ_OS="mac.txt" ;;
    *) die "Unsupported platform: $OS-$ARCH (supported: Linux x86_64, macOS arm64/x86_64)";;
esac

PBS_URL="https://github.com/astral-sh/python-build-standalone/releases/download/${PBS_TAG}/cpython-${PY_VER}%2B${PBS_TAG}-${PBS_TARGET}-install_only.tar.gz"
REQ="$REPO/packaging/requirements"
RUNTIME_DIR="$(mkdir -p "$RUNTIME_DIR" && cd "$RUNTIME_DIR" && pwd)"
PY_ROOT="$RUNTIME_DIR/python"
PY_BIN="$PY_ROOT/bin/python3"
BIN_DIR="$RUNTIME_DIR/bin"

say "Repo: $REPO"
say "Runtime: $RUNTIME_DIR (OS=$OS arch=$ARCH target=$PBS_TARGET)"

mkdir -p "$BIN_DIR"

# ---------------------------------------------------------------------------
# 1. Python 3.11.18 runtime
# ---------------------------------------------------------------------------
if [ ! -x "$PY_BIN" ]; then
    TAR="$RUNTIME_DIR/cpython-${PY_VER}-install_only.tar.gz"
    if [ ! -f "$TAR" ]; then
        say "Downloading Python ${PY_VER} (${PBS_TARGET}, python-build-standalone ${PBS_TAG})"
        curl -fL --retry 3 --retry-delay 5 -o "$TAR" "$PBS_URL"
    fi
    SIZE="$(wc -c < "$TAR" | tr -d ' ')"
    [ "$SIZE" -gt 10000000 ] || die "Downloaded archive too small ($SIZE bytes)"
    say "Extracting ($((SIZE / 1024 / 1024)) MB)…"
    TMP="$(mktemp -d)"
    tar -xzf "$TAR" -C "$TMP"
    [ -x "$TMP/python/bin/python3" ] || die "Unexpected PBS archive layout (python/bin/python3 missing)"
    rm -rf "$PY_ROOT"
    mv "$TMP/python" "$PY_ROOT"
    rm -rf "$TMP" "$TAR"
else
    say "Python runtime already present: $PY_ROOT"
fi
chmod +x "$PY_BIN" "$PY_ROOT/bin/"* 2>/dev/null || true
PYVER="$("$PY_BIN" -c 'import sys; print(".".join(map(str, sys.version_info[:3])))')"
say "Python: $PYVER ($PY_BIN)"
case "$PYVER" in 3.11.*) ;; *) die "Expected Python 3.11.x, got $PYVER";; esac

# ---------------------------------------------------------------------------
# 2. pip dependencies
# ---------------------------------------------------------------------------
if [ "$SKIP_PIP" = "0" ]; then
    export PYTHONNOUSERSITE=1
    PIP_COMMON=(-m pip install --disable-pip-version-check --no-warn-script-location --progress-bar off --timeout 60 --retries 3)
    say "pip: base.txt + ${REQ_OS}"
    "$PY_BIN" "${PIP_COMMON[@]}" -r "$REQ/base.txt" -r "$REQ/$REQ_OS"
    say "pip: colab.txt (google-colab-cli 0.8.1; --ignore-requires-python: metadata says >=3.12)"
    "$PY_BIN" "${PIP_COMMON[@]}" --ignore-requires-python -r "$REQ/colab.txt"
    say "pip: insightface==2.2 (--no-deps; opencv-python / onnxruntime already pinned)"
    "$PY_BIN" "${PIP_COMMON[@]}" --no-deps "insightface==2.2"
    say "Runtime import self-check"
    "$PY_BIN" - <<'PY'
import importlib, sys
mods = ["customtkinter", "PIL", "numpy", "scipy", "sounddevice", "soundfile", "requests",
        "insightface", "cv2", "imageio_ffmpeg", "pyvirtualcam",
        "onnx", "skimage", "tqdm", "keyring", "keyrings.alt", "google_auth_oauthlib",
        "colab_cli", "colab_cli.cli", "onnxruntime"]
if sys.platform != "darwin":
    mods.append("cv2_enumerate_cameras")
for m in mods:
    importlib.import_module(m)
import onnxruntime as ort
prov = ort.get_available_providers()
print("onnxruntime providers:", prov)
assert "CPUExecutionProvider" in prov, prov
print("IMPORTS_OK")
PY
else
    echo "NOTE: skipping pip (-SkipPip)" >&2
fi

# ---------------------------------------------------------------------------
# 3. rvc-client (Rust)
# ---------------------------------------------------------------------------
if [ "$SKIP_RVC" = "0" ]; then
    RVC_SRC="$REPO/voice/rvc-client-rs"
    if [ -f "$RVC_SRC/Cargo.toml" ]; then
        if ! command -v cargo >/dev/null 2>&1; then
            for c in "$HOME/.cargo/bin/cargo" "/usr/local/cargo/bin/cargo"; do
                [ -x "$c" ] && export PATH="$(dirname "$c"):$PATH" && break
            done
        fi
        command -v cargo >/dev/null 2>&1 || die "cargo not found — install Rust (rustup) or pass --skip-rvc"
        say "Building rvc-client (cargo build --release)"
        (cd "$RVC_SRC" && cargo build --release)
        [ -f "$RVC_SRC/target/release/rvc-client" ] || die "rvc-client binary not found after build"
        cp -f "$RVC_SRC/target/release/rvc-client" "$BIN_DIR/$RVC_OUT"
        chmod +x "$BIN_DIR/$RVC_OUT"
        say "rvc-client -> $BIN_DIR/$RVC_OUT ($(wc -c < "$BIN_DIR/$RVC_OUT" | tr -d ' ') bytes)"
    else
        echo "WARN: voice/rvc-client-rs/Cargo.toml not found; skipping rvc-client" >&2
    fi
else
    echo "NOTE: skipping rvc-client (-SkipRvc)" >&2
fi

# ---------------------------------------------------------------------------
# 4. Summary
# ---------------------------------------------------------------------------
SIZE="$(du -sk "$RUNTIME_DIR" | cut -f1)"
say "Runtime ready: $RUNTIME_DIR (${SIZE} KB)"
say "Layout: runtime/python/bin/python3, runtime/bin/rvc-client"
say "Next: bash packaging/linux/build.sh   (or packaging/macos/build.sh on macOS)"
