#!/usr/bin/env bash
# VirtualLive — build Linux release artifacts from a staged app tree.
#
# Expected staged tree (the repo itself, after CI has prepared runtime/):
#   <repo>/app.py, vl/, voice/, faceswap/, assets/, docs/, scripts/,
#   runtime/python/bin/python3, runtime/bin/rvc-client, packaging/linux/...
#
# Outputs (into <outdir>, default ./dist):
#   VirtualLive-<ver>-linux-x64.tar.gz   (contains VirtualLive/ with install.sh)
#   VirtualLive-<ver>-linux-amd64.deb    (installs to /opt/virtuallive + /usr/bin/virtuallive)
#
# Usage:
#   bash packaging/linux/build.sh [--version 1.1.0] [--outdir dist] [--repo .] [--skip-tar] [--skip-deb]
set -euo pipefail

VERSION="1.3.0"
OUTDIR="dist"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
SKIP_TAR=0
SKIP_DEB=0
ARCH="$(uname -m)"
case "$ARCH" in
    x86_64|amd64) ARCH_DEB="amd64"; ARCH_TAR="x64" ;;
    aarch64|arm64) ARCH_DEB="arm64"; ARCH_TAR="arm64" ;;
    *) echo "Unsupported architecture: $ARCH" >&2; exit 1 ;;
esac

while [ $# -gt 0 ]; do
    case "$1" in
        --version) shift; VERSION="${1:?}";;
        --outdir) shift; OUTDIR="${1:?}";;
        --repo) shift; REPO="$(cd "${1:?}" && pwd)";;
        --skip-tar) SKIP_TAR=1;;
        --skip-deb) SKIP_DEB=1;;
        -h|--help) sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit 0;;
        *) echo "Unknown option: $1" >&2; exit 2;;
    esac
    shift
done

REPO="$(cd "$REPO" && pwd)"
OUTDIR="$(mkdir -p "$OUTDIR" && cd "$OUTDIR" && pwd)"
NAME="VirtualLive-$VERSION-linux-$ARCH_TAR"
DEB_NAME="VirtualLive-$VERSION-linux-$ARCH_DEB.deb"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

say() { printf '==> %s\n' "$*"; }
die() { echo "ERROR: $*" >&2; exit 1; }

[ -f "$REPO/app.py" ] || die "app.py not found in $REPO"
[ -x "$REPO/runtime/python/bin/python3" ] || die "runtime/python/bin/python3 not found in $REPO (run the runtime staging step first)"
[ -f "$REPO/assets/virtuallive.png" ] || die "assets/virtuallive.png not found"
[ -f "$REPO/packaging/linux/install.sh" ] || die "packaging/linux/install.sh not found"
[ -f "$REPO/packaging/linux/virtuallive.desktop" ] || die "packaging/linux/virtuallive.desktop not found"

say "Repo: $REPO | version: $VERSION | arch: $ARCH_TAR/$ARCH_DEB | out: $OUTDIR"

# Copy the shippable payload (same excludes as packaging/windows/build.ps1).
stage_payload() {
    local dest="$1"
    mkdir -p "$dest"
    tar -C "$REPO" \
        --exclude='./.git' --exclude='./.github' --exclude='./dist' --exclude='./build' \
        --exclude='./runtime' \
        --exclude='./voice/accounts' --exclude='./voice/winaccounts' --exclude='./voice/pycolab' \
        --exclude='./voice/voices/*' --exclude='./voice/settings.json' \
        --exclude='./voice/logs' --exclude='./voice/train_jobs' --exclude='./voice/voices_incoming' \
        --exclude='./voice/rvc-client-rs/target' --exclude='./voice/rvc-client-rs/target*' \
        --exclude='./faceswap/models' --exclude='./faceswap/logs' --exclude='./faceswap/outputs' \
        --exclude='./faceswap/samples' --exclude='./faceswap/.venv' --exclude='./faceswap/_dlc_probe' \
        --exclude='./cloud-pack' --exclude='./cache' --exclude='./logs' \
        --exclude='./packaging/launcher-rs/target' \
        --exclude='*/__pycache__' --exclude='*.pyc' --exclude='*.pyo' \
        --exclude='./voice/voices.json' --exclude='./VBCABLE_Driver_Pack*.zip' --exclude='./BlackHole*.pkg' \
        -cf - . | tar -C "$dest" -xf -
    # strip top-level dirs that are not needed in the payload
    for d in packaging .github .git; do
        rm -rf "$dest/$d" 2>/dev/null || true
    done
    # runtime (python + rvc-client) — copied separately, exactly
    cp -a "$REPO/runtime/." "$dest/runtime/"
    # empty writable data dirs + tracked registry
    mkdir -p "$dest/voice/voices" "$dest/voice/accounts" "$dest/faceswap/models" \
             "$dest/faceswap/logs" "$dest/faceswap/outputs" "$dest/cloud-pack/voice" \
             "$dest/cache" "$dest/logs"
    if [ -f "$REPO/voice/voices/voices.json" ]; then
        cp -f "$REPO/voice/voices/voices.json" "$dest/voice/voices/voices.json"
    else
        printf '{"default": "", "voices": []}\n' > "$dest/voice/voices/voices.json"
    fi
    chmod +x "$dest/runtime/python/bin/python3" 2>/dev/null || true
    chmod +x "$dest/runtime/bin/rvc-client" 2>/dev/null || true
    chmod +x "$dest/scripts/"*.sh 2>/dev/null || true
    # keep checksums / docs
    cp -f "$REPO/README_RU.md" "$REPO/README.md" "$REPO/LICENSE" "$REPO/NOTICE.md" "$REPO/PRIVACY.md" "$REPO/THIRD_PARTY.md" "$REPO/CHANGELOG.md" "$dest/" 2>/dev/null || true
}

# ---------------------------------------------------------------------------
# 1. tar.gz
# ---------------------------------------------------------------------------
if [ "$SKIP_TAR" = "0" ]; then
    say "Building $NAME.tar.gz"
    ROOT="$TMP/$NAME"
    stage_payload "$ROOT/VirtualLive"
    # install.sh is shipped inside the archive; also as a top-level entry point
    cp -f "$REPO/packaging/linux/install.sh" "$ROOT/VirtualLive/install.sh"
    cp -f "$REPO/packaging/linux/virtuallive.desktop" "$ROOT/VirtualLive/virtuallive.desktop"
    chmod +x "$ROOT/VirtualLive/install.sh" "$ROOT/VirtualLive/scripts/"*.sh 2>/dev/null || true
    cat > "$ROOT/README_LINUX.txt" <<EOF
VirtualLive $VERSION — Linux ($ARCH_TAR)
==========================================

Быстрая установка:
  1. Распакуйте архив:  tar -xzf $NAME.tar.gz
  2. Запустите:         cd $NAME && ./VirtualLive/install.sh
     (или: bash VirtualLive/install.sh)
  Скрипт скопирует приложение в ~/.local/share/VirtualLive, создаст ярлык
  в меню и на Рабочем столе, настроит виртуальный кабель PipeWire/PulseAudio
  (VirtualLive_Cable) и запустит VirtualLive.

  Опции: --no-cable (не настраивать кабель), --no-launch (не запускать),
         --dir DIR (другая папка установки).

  Требования: x86_64 Linux с glibc >= 2.28 (Ubuntu 22.04+, Debian 12+,
  Fedora 38+), X11/XWayland, PipeWire или PulseAudio, OpenSSH-клиент (ssh),
  интернет для Colab и загрузки моделей. Root-права не нужны.

  Первый запуск: вкладка «Установка» → скачать модели и голос, войти
  в свой Google-аккаунт (Colab), при необходимости установить виртуальный
  кабель (PipeWire/PulseAudio). Приложение само поднимает/переподключает T4.

  .deb (бонус): sudo apt install ./VirtualLive-$VERSION-linux-$ARCH_DEB.deb
  затем запустите `virtuallive` — при первом запуске приложение
  копируется в ~/.local/share/VirtualLive (данные должны быть writable).

Документация: README_RU.md / README.md внутри VirtualLive/.
Лицензия: GNU AGPL-3.0 (LICENSE). Третьи стороны: THIRD_PARTY.md,
NOTICE.md (вендоренный Deep-Live-Cam, AGPL-3.0).
EOF
    tar -C "$TMP" -czf "$OUTDIR/$NAME.tar.gz" "$NAME"
    say "Created $OUTDIR/$NAME.tar.gz ($(du -h "$OUTDIR/$NAME.tar.gz" | cut -f1))"
fi

# ---------------------------------------------------------------------------
# 2. .deb
# ---------------------------------------------------------------------------
if [ "$SKIP_DEB" = "0" ]; then
    command -v dpkg-deb >/dev/null 2>&1 || { echo "WARN: dpkg-deb not found; skipping .deb" >&2; exit 0; }
    say "Building $DEB_NAME"
    DEBROOT="$TMP/deb"
    mkdir -p "$DEBROOT/DEBIAN" "$DEBROOT/opt/virtuallive" "$DEBROOT/usr/bin" \
             "$DEBROOT/usr/share/applications" "$DEBROOT/usr/share/icons/hicolor/256x256/apps" \
             "$DEBROOT/usr/share/doc/virtuallive"
    stage_payload "$DEBROOT/opt/virtuallive"
    # The .deb payload does not need install.sh at its root, but scripts are kept.
    cp -f "$REPO/packaging/linux/virtuallive.desktop" "$DEBROOT/usr/share/applications/virtuallive.desktop"
    sed -i "s|^Exec=.*|Exec=/usr/bin/virtuallive|" "$DEBROOT/usr/share/applications/virtuallive.desktop"
    cp -f "$REPO/assets/virtuallive.png" "$DEBROOT/usr/share/icons/hicolor/256x256/apps/virtuallive.png"
    cp -f "$REPO/LICENSE" "$DEBROOT/usr/share/doc/virtuallive/copyright"
    cp -f "$REPO/README_RU.md" "$DEBROOT/usr/share/doc/virtuallive/README_RU.md"
    cp -f "$REPO/README.md" "$DEBROOT/usr/share/doc/virtuallive/README.md" 2>/dev/null || true
    cp -f "$REPO/NOTICE.md" "$DEBROOT/usr/share/doc/virtuallive/NOTICE.md" 2>/dev/null || true
    cp -f "$REPO/PRIVACY.md" "$DEBROOT/usr/share/doc/virtuallive/PRIVACY.md" 2>/dev/null || true
    cp -f "$REPO/THIRD_PARTY.md" "$DEBROOT/usr/share/doc/virtuallive/THIRD_PARTY.md" 2>/dev/null || true

    # /usr/bin/virtuallive: first run copies the payload into the user's home
    # (the app keeps all data under its own root), later runs exec directly.
    cat > "$DEBROOT/usr/bin/virtuallive" <<'EOF'
#!/usr/bin/env bash
# VirtualLive launcher (installed by the .deb).
# The app keeps its data inside its own root, so on first run we copy the
# payload from /opt/virtuallive into ~/.local/share/VirtualLive and run it there.
set -euo pipefail
INSTALL_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/VirtualLive"
if [ ! -f "$INSTALL_DIR/app.py" ] || [ ! -x "$INSTALL_DIR/runtime/python/bin/python3" ]; then
    echo "==> First run: copying VirtualLive to $INSTALL_DIR (this takes a moment)…"
    mkdir -p "$INSTALL_DIR"
    tar -C /opt/virtuallive --exclude='./voice/accounts' --exclude='./voice/voices/*' \
        --exclude='./voice/settings.json' --exclude='./faceswap/models' \
        --exclude='./cloud-pack' --exclude='./cache' --exclude='./logs' \
        -cf - . | tar -C "$INSTALL_DIR" -xf -
    mkdir -p "$INSTALL_DIR/voice/voices" "$INSTALL_DIR/voice/accounts" "$INSTALL_DIR/faceswap/models" \
             "$INSTALL_DIR/faceswap/logs" "$INSTALL_DIR/faceswap/outputs" "$INSTALL_DIR/cloud-pack/voice" \
             "$INSTALL_DIR/cache" "$INSTALL_DIR/logs"
    if [ ! -f "$INSTALL_DIR/voice/voices/voices.json" ] && [ -f /opt/virtuallive/voice/voices/voices.json ]; then
        cp -f /opt/virtuallive/voice/voices/voices.json "$INSTALL_DIR/voice/voices/voices.json"
    fi
    chmod +x "$INSTALL_DIR/runtime/python/bin/python3" "$INSTALL_DIR/runtime/bin/rvc-client" 2>/dev/null || true
    chmod +x "$INSTALL_DIR/scripts/"*.sh 2>/dev/null || true
fi
# Create/refresh desktop shortcuts on every launch (cheap, idempotent).
"$INSTALL_DIR/scripts/linux_desktop_shortcut.sh" >/dev/null 2>&1 || true
cd "$INSTALL_DIR"
exec "$INSTALL_DIR/runtime/python/bin/python3" "$INSTALL_DIR/app.py" "$@"
EOF
    chmod +x "$DEBROOT/usr/bin/virtuallive"

    # Shortcut helper inside the payload.
    cat > "$DEBROOT/opt/virtuallive/scripts/linux_desktop_shortcut.sh" <<'EOF'
#!/usr/bin/env bash
# Refresh the VirtualLive menu/Desktop shortcuts for the per-user install.
set -euo pipefail
INSTALL_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/VirtualLive"
APP_DESKTOP="${XDG_DATA_HOME:-$HOME/.local/share}/applications/virtuallive.desktop"
DESKTOP_DIR="$(xdg-user-dir DESKTOP 2>/dev/null || true)"
[ -n "$DESKTOP_DIR" ] || DESKTOP_DIR="$HOME/Desktop"
mkdir -p "$(dirname "$APP_DESKTOP")"
cat > "$APP_DESKTOP" <<DESK
[Desktop Entry]
Type=Application
Version=1.0
Name=VirtualLive
Comment=Real-time voice changer (RVC v2) and face swap
Comment[ru]=Изменение голоса (RVC v2) и замена лиц в реальном времени
Exec=sh -c 'cd "$INSTALL_DIR" && exec runtime/python/bin/python3 app.py'
Path=$INSTALL_DIR
Icon=$INSTALL_DIR/assets/virtuallive.png
Terminal=false
Categories=AudioVideo;Audio;Video;Utility;
StartupNotify=true
StartupWMClass=VirtualLive
Keywords=voice;rvc;faceswap;webcam;colab;
DESK
chmod +x "$APP_DESKTOP" 2>/dev/null || true
if [ -d "$DESKTOP_DIR" ]; then
    cp -f "$APP_DESKTOP" "$DESKTOP_DIR/virtuallive.desktop" 2>/dev/null || true
    chmod +x "$DESKTOP_DIR/virtuallive.desktop" 2>/dev/null || true
    command -v gio >/dev/null 2>&1 && gio set "$DESKTOP_DIR/virtuallive.desktop" metadata::trusted true >/dev/null 2>&1 || true
fi
command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$(dirname "$APP_DESKTOP")" >/dev/null 2>&1 || true
EOF
    chmod +x "$DEBROOT/opt/virtuallive/scripts/linux_desktop_shortcut.sh"

    INSTALLED_KB="$(du -sk "$DEBROOT/opt/virtuallive" | cut -f1)"
    cat > "$DEBROOT/DEBIAN/control" <<EOF
Package: virtuallive
Version: $VERSION
Section: sound
Priority: optional
Architecture: $ARCH_DEB
Installed-Size: $INSTALLED_KB
Depends: libc6 (>= 2.28), libasound2 | libasound2t64, libportaudio2, libgl1, libglib2.0-0 | libglib2.0-0t64, libsm6, libxext6, libxrender1, libxcb1, libxkbcommon0, libdbus-1-3 | libdbus-1-3t64, libegl1, libfontconfig1, libfreetype6, libgomp1, libstdc++6, xdg-utils, openssh-client
Recommends: pipewire | pulseaudio, ffmpeg, libnotify-bin
Suggests: obs-studio
Maintainer: VirtualLive contributors <https://github.com/AkitaFI/VirtualLive>
Homepage: https://github.com/AkitaFI/VirtualLive
Description: VirtualLive — real-time voice changer (RVC v2) and face swap
 VirtualLive combines an RVC v2 real-time voice changer (Colab T4 or local
 GPU/CPU) and an InsightFace-based face swap (photo, video, webcam) in a
 single desktop app with a built-in installer tab for drivers, models,
 voices and Google Colab accounts.
 .
 The .deb installs the payload to /opt/virtuallive; on first launch the
 virtuallive wrapper copies it into ~/.local/share/VirtualLive so all user
 data stays in a writable per-user directory.  Virtual audio cable:
 PipeWire/PulseAudio null-sink "VirtualLive_Cable" (no root needed).
EOF
    cat > "$DEBROOT/DEBIAN/postinst" <<'EOF'
#!/bin/sh
set -e
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database -q /usr/share/applications || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -q -t /usr/share/icons/hicolor || true
fi
exit 0
EOF
    cat > "$DEBROOT/DEBIAN/postrm" <<'EOF'
#!/bin/sh
set -e
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database -q /usr/share/applications || true
fi
exit 0
EOF
    chmod 755 "$DEBROOT/DEBIAN/postinst" "$DEBROOT/DEBIAN/postrm"
    find "$DEBROOT" -type d -exec chmod 755 {} +
    dpkg-deb --build --root-owner-group "$DEBROOT" "$OUTDIR/$DEB_NAME" >/dev/null
    say "Created $OUTDIR/$DEB_NAME ($(du -h "$OUTDIR/$DEB_NAME" | cut -f1))"
fi

say "Done. Artifacts in $OUTDIR:"
ls -lh "$OUTDIR" | sed -n '1,20p'
