#!/usr/bin/env bash
# VirtualLive — build macOS release artifacts from a staged app tree.
#
# Expected staged tree: the repo with runtime/python/bin/python3,
# runtime/bin/rvc-client, assets/virtuallive.icns, and packaging/macos/*.
# Runs on macOS (hdiutil, codesign, ditto are macOS-only); on other platforms
# it can still build the .app folder and .zip with --no-dmg.
#
# Outputs (into <outdir>, default ./dist):
#   VirtualLive-<ver>-macos-<arch>.zip   (VirtualLive.app + install helpers)
#   VirtualLive-<ver>-macos-<arch>.dmg   (VirtualLive.app + "Установить VirtualLive.command")
#
# Usage:
#   bash packaging/macos/build.sh [--version 1.1.0] [--outdir dist] [--repo .] [--no-dmg] [--arch arm64|x64]
#
# Notes:
#   * VirtualLive.app/Contents/Resources/app holds the whole app (app.py, vl,
#     voice, faceswap, runtime, ...).  Installed to ~/Applications so the app
#     root stays writable (voices, accounts, models, cache, logs).
#   * The bundle is ad-hoc signed (codesign --sign -) when codesign is present;
#     it is NOT notarized.  First launch: right-click → Open (Gatekeeper).
#   * BlackHole 2ch is NOT bundled; the app's Install tab downloads the
#     official pkg from existential.audio and runs installer with admin rights.
set -euo pipefail

VERSION="1.3.0"
OUTDIR="dist"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
NO_DMG=0
ARCH_OVERRIDE=""
HOST_OS="$(uname -s)"
HOST_ARCH="$(uname -m)"

while [ $# -gt 0 ]; do
    case "$1" in
        --version) shift; VERSION="${1:?}";;
        --outdir) shift; OUTDIR="${1:?}";;
        --repo) shift; REPO="$(cd "${1:?}" && pwd)";;
        --no-dmg) NO_DMG=1;;
        --arch) shift; ARCH_OVERRIDE="${1:?}";;
        -h|--help) sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; exit 0;;
        *) echo "Unknown option: $1" >&2; exit 2;;
    esac
    shift
done

REPO="$(cd "$REPO" && pwd)"
OUTDIR="$(mkdir -p "$OUTDIR" && cd "$OUTDIR" && pwd)"
case "${ARCH_OVERRIDE:-$HOST_ARCH}" in
    arm64|aarch64) ARCH="arm64" ;;
    x64|x86_64|amd64) ARCH="x64" ;;
    *) echo "Unsupported arch: ${ARCH_OVERRIDE:-$HOST_ARCH}" >&2; exit 1 ;;
esac

NAME="VirtualLive-$VERSION-macos-$ARCH"
APP="$NAME/VirtualLive.app"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

say() { printf '==> %s\n' "$*"; }
die() { echo "ERROR: $*" >&2; exit 1; }

[ -f "$REPO/app.py" ] || die "app.py not found in $REPO"
[ -x "$REPO/runtime/python/bin/python3" ] || die "runtime/python/bin/python3 not found in $REPO (stage the runtime first)"
[ -f "$REPO/packaging/macos/Info.plist" ] || die "packaging/macos/Info.plist not found"
[ -f "$REPO/packaging/macos/VirtualLive" ] || die "packaging/macos/VirtualLive launcher not found"

say "Repo: $REPO | version: $VERSION | arch: $ARCH | out: $OUTDIR"

# --- 1. payload ---------------------------------------------------------------
mkdir -p "$TMP/$APP/Contents/MacOS" "$TMP/$APP/Contents/Resources"
RES_APP="$TMP/$APP/Contents/Resources/app"
mkdir -p "$RES_APP"

tar -C "$REPO" \
    --exclude='./.git' --exclude='./.github' --exclude='./dist' --exclude='./build' \
    --exclude='./runtime' --exclude='./packaging' \
    --exclude='./voice/accounts' --exclude='./voice/winaccounts' --exclude='./voice/pycolab' \
    --exclude='./voice/voices/*' --exclude='./voice/settings.json' \
    --exclude='./voice/logs' --exclude='./voice/train_jobs' --exclude='./voice/voices_incoming' \
    --exclude='./voice/rvc-client-rs/target' --exclude='./voice/rvc-client-rs/target*' \
    --exclude='./faceswap/models' --exclude='./faceswap/logs' --exclude='./faceswap/outputs' \
    --exclude='./faceswap/samples' --exclude='./faceswap/.venv' --exclude='./faceswap/_dlc_probe' \
    --exclude='./cloud-pack' --exclude='./cache' --exclude='./logs' \
    --exclude='*/__pycache__' --exclude='*.pyc' --exclude='*.pyo' \
    --exclude='./VBCABLE_Driver_Pack*.zip' --exclude='./BlackHole*.pkg' \
    -cf - . | tar -C "$RES_APP" -xf -

# runtime (python + rvc-client) — exact copy, symlinks preserved
mkdir -p "$RES_APP/runtime"
cp -a "$REPO/runtime/." "$RES_APP/runtime/"
chmod +x "$RES_APP/runtime/python/bin/python3" 2>/dev/null || true
chmod +x "$RES_APP/runtime/bin/rvc-client" 2>/dev/null || true

# writable data dirs + tracked registry
mkdir -p "$RES_APP/voice/voices" "$RES_APP/voice/accounts" "$RES_APP/faceswap/models" \
         "$RES_APP/faceswap/logs" "$RES_APP/faceswap/outputs" "$RES_APP/cloud-pack/voice" \
         "$RES_APP/cache" "$RES_APP/logs"
if [ -f "$REPO/voice/voices/voices.json" ]; then
    cp -f "$REPO/voice/voices/voices.json" "$RES_APP/voice/voices/voices.json"
else
    printf '{"default": "", "voices": []}\n' > "$RES_APP/voice/voices/voices.json"
fi
chmod +x "$RES_APP/scripts/"*.sh 2>/dev/null || true
cp -f "$REPO/README_RU.md" "$REPO/README.md" "$REPO/LICENSE" "$REPO/NOTICE.md" "$REPO/PRIVACY.md" "$REPO/THIRD_PARTY.md" "$REPO/CHANGELOG.md" "$RES_APP/" 2>/dev/null || true

# The macOS Python runtime must not rely on a framework Python; PBS is relocatable.
# Remove AppleDouble/quarantine leftovers just in case.
find "$TMP/$NAME" -name '._*' -delete 2>/dev/null || true
find "$TMP/$NAME" -name '.DS_Store' -delete 2>/dev/null || true

# --- 2. bundle files ------------------------------------------------------------
cp -f "$REPO/packaging/macos/VirtualLive" "$TMP/$APP/Contents/MacOS/VirtualLive"
chmod +x "$TMP/$APP/Contents/MacOS/VirtualLive"

# Info.plist with version/arch substituted
sed -e "s/@VERSION@/$VERSION/g" -e "s/@BUNDLE_EXEC@/VirtualLive/g" \
    "$REPO/packaging/macos/Info.plist" > "$TMP/$APP/Contents/Info.plist"

if [ -f "$REPO/assets/virtuallive.icns" ]; then
    cp -f "$REPO/assets/virtuallive.icns" "$TMP/$APP/Contents/Resources/virtuallive.icns"
else
    echo "WARN: assets/virtuallive.icns missing — building without app icon" >&2
fi

# Copy installer helpers into the zip/dmg root (next to the .app)
cp -f "$REPO/packaging/macos/install.command" "$TMP/$NAME/Установить VirtualLive.command"
chmod +x "$TMP/$NAME/Установить VirtualLive.command"
cp -f "$REPO/README_RU.md" "$TMP/$NAME/README_RU.txt" 2>/dev/null || true
cp -f "$REPO/LICENSE" "$TMP/$NAME/LICENSE.txt" 2>/dev/null || true

# PkgInfo + ad-hoc signature (best effort; required for arm64 to run at all)
printf 'APPL????' > "$TMP/$APP/Contents/PkgInfo"
if command -v codesign >/dev/null 2>&1; then
    say "Ad-hoc signing the app bundle (codesign --force --deep --sign -)"
    codesign --force --deep --sign - --timestamp=none "$TMP/$APP" >/dev/null 2>&1 \
        || echo "WARN: ad-hoc codesign failed; the app may need right-click → Open on first launch" >&2
fi

# Strip extended attributes (quarantine) before archiving.
if command -v xattr >/dev/null 2>&1; then
    xattr -cr "$TMP/$NAME" 2>/dev/null || true
fi

# --- 3. zip ---------------------------------------------------------------------
say "Building $NAME.zip"
(cd "$TMP" && zip -qry -9 "$OUTDIR/$NAME.zip" "$NAME")
say "Created $OUTDIR/$NAME.zip ($(du -h "$OUTDIR/$NAME.zip" | cut -f1))"

# --- 4. dmg (macOS only) ---------------------------------------------------------
if [ "$NO_DMG" = "0" ] && [ "$HOST_OS" = "Darwin" ] && command -v hdiutil >/dev/null 2>&1; then
    say "Building $NAME.dmg"
    DMG_ROOT="$TMP/dmg"
    mkdir -p "$DMG_ROOT"
    cp -R "$TMP/$NAME/." "$DMG_ROOT/"
    # Make sure the .app is at the root of the volume, plus install helper.
    ln -sfn /Applications "$DMG_ROOT/Applications" 2>/dev/null || true
    hdiutil create -volname "VirtualLive $VERSION" -srcfolder "$DMG_ROOT" -ov -format UDZO \
        "$OUTDIR/$NAME.dmg" >/dev/null
    say "Created $OUTDIR/$NAME.dmg ($(du -h "$OUTDIR/$NAME.dmg" | cut -f1))"
else
    echo "NOTE: .dmg skipped (needs macOS + hdiutil; use a macOS runner to build it)" >&2
fi

say "Done. Artifacts in $OUTDIR:"
ls -lh "$OUTDIR" | sed -n '1,20p'
