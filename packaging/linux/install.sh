#!/usr/bin/env bash
# VirtualLive — Linux installer for the tar.gz distribution (and the first-run
# bootstrap used by the .deb wrapper).
#
# Extracts the bundled VirtualLive app (app.py + runtime/) into
# ~/.local/share/VirtualLive, creates a .desktop launcher (menu + Desktop),
# optionally configures the PipeWire/PulseAudio virtual cable, and starts the app.
#
# Usage:
#   ./install.sh                 # install to ~/.local/share/VirtualLive and create shortcuts
#   ./install.sh --no-cable      # skip virtual cable setup
#   ./install.sh --no-launch     # do not start the app at the end
#   ./install.sh --dir DIR       # custom install directory
#   ./install.sh --from-deb      # internal: first-run copy from /opt/virtuallive (used by .deb wrapper)
#
# The .deb installs the payload to /opt/virtuallive and a /usr/bin/virtuallive
# wrapper runs this script with --from-deb on first launch, because the app
# keeps all of its data under its own root (which must be writable).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/VirtualLive"
SRC_DIR="$SCRIPT_DIR"
FROM_DEB=0
DO_CABLE=1
DO_LAUNCH=1
CABLE_SCRIPT="$SCRIPT_DIR/scripts/linux_virtual_cable.sh"

while [ $# -gt 0 ]; do
    case "$1" in
        --no-cable) DO_CABLE=0 ;;
        --no-launch) DO_LAUNCH=0 ;;
        --dir) shift; INSTALL_DIR="${1:?--dir needs a path}" ;;
        --from-deb) FROM_DEB=1; SRC_DIR="/opt/virtuallive" ;;
        --source) shift; SRC_DIR="${1:?--source needs a path}" ;;
        -h|--help) sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "Unknown option: $1" >&2; exit 2 ;;
    esac
    shift
done

say() { printf '==> %s\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*" >&2; }

if [ "$FROM_DEB" = "1" ]; then
    CABLE_SCRIPT="/opt/virtuallive/scripts/linux_virtual_cable.sh"
fi

# --- sanity checks -----------------------------------------------------------
if [ ! -f "$SRC_DIR/app.py" ]; then
    echo "ERROR: app.py not found in $SRC_DIR — run install.sh from the extracted archive or use the .deb." >&2
    exit 1
fi
if [ ! -x "$SRC_DIR/runtime/python/bin/python3" ]; then
    echo "ERROR: bundled runtime not found at $SRC_DIR/runtime/python/bin/python3" >&2
    exit 1
fi

# --- stop a running instance (so files can be replaced) -----------------------
if command -v pkill >/dev/null 2>&1; then
    pkill -f "$INSTALL_DIR/app.py" >/dev/null 2>&1 || true
fi

# --- copy the application into a writable per-user directory ------------------
mkdir -p "$INSTALL_DIR"
SRC_ABS="$(cd "$SRC_DIR" && pwd)"
DEST_ABS="$(cd "$INSTALL_DIR" && pwd)"
if [ "$SRC_ABS" != "$DEST_ABS" ]; then
    say "Installing VirtualLive to $INSTALL_DIR"
    # Merge-copy app + runtime; never overwrite user data (voices, accounts,
    # models, settings, cache, logs).  tar is used because it excludes paths
    # reliably without needing rsync.
    tar -C "$SRC_ABS" \
        --exclude='./voice/accounts' --exclude='./voice/winaccounts' \
        --exclude='./voice/voices/*' --exclude='./voice/settings.json' \
        --exclude='./voice/logs' --exclude='./voice/train_jobs' --exclude='./voice/voices_incoming' \
        --exclude='./faceswap/models' --exclude='./faceswap/logs' --exclude='./faceswap/outputs' \
        --exclude='./cloud-pack' --exclude='./cache' --exclude='./logs' \
        -cf - . | tar -C "$DEST_ABS" -xf -
    # Only seed the voices registry when the user does not have one yet.
    if [ ! -f "$DEST_ABS/voice/voices/voices.json" ] && [ -f "$SRC_ABS/voice/voices/voices.json" ]; then
        mkdir -p "$DEST_ABS/voice/voices"
        cp -f "$SRC_ABS/voice/voices/voices.json" "$DEST_ABS/voice/voices/voices.json"
    fi
else
    say "Using existing install at $INSTALL_DIR"
fi
mkdir -p "$INSTALL_DIR/voice/voices" "$INSTALL_DIR/voice/accounts" "$INSTALL_DIR/faceswap/models" \
         "$INSTALL_DIR/faceswap/logs" "$INSTALL_DIR/faceswap/outputs" "$INSTALL_DIR/cloud-pack/voice" \
         "$INSTALL_DIR/cache" "$INSTALL_DIR/logs"
chmod +x "$INSTALL_DIR/runtime/python/bin/python3" 2>/dev/null || true
chmod +x "$INSTALL_DIR/runtime/bin/rvc-client" 2>/dev/null || true
chmod +x "$INSTALL_DIR/scripts/"*.sh 2>/dev/null || true

# --- desktop entries ----------------------------------------------------------
APP_DESKTOP="${XDG_DATA_HOME:-$HOME/.local/share}/applications/virtuallive.desktop"
DESKTOP_DIR="$(xdg-user-dir DESKTOP 2>/dev/null || true)"
[ -n "$DESKTOP_DIR" ] || DESKTOP_DIR="$HOME/Desktop"
[ -d "$DESKTOP_DIR" ] || DESKTOP_DIR=""
ICON_PATH="$INSTALL_DIR/assets/virtuallive.png"

mkdir -p "$(dirname "$APP_DESKTOP")"
cat > "$APP_DESKTOP" <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=VirtualLive
Comment=Real-time voice changer (RVC v2) and face swap
Comment[ru]=Изменение голоса (RVC v2) и замена лиц в реальном времени
Exec=sh -c 'cd "$INSTALL_DIR" && exec runtime/python/bin/python3 app.py'
Path=$INSTALL_DIR
Icon=$ICON_PATH
Terminal=false
Categories=AudioVideo;Audio;Video;Utility;
StartupNotify=true
StartupWMClass=VirtualLive
Keywords=voice;rvc;faceswap;webcam;colab;
EOF
chmod +x "$APP_DESKTOP" 2>/dev/null || true
say "Desktop entry: $APP_DESKTOP"

if [ -n "$DESKTOP_DIR" ] && [ -d "$DESKTOP_DIR" ]; then
    cp -f "$APP_DESKTOP" "$DESKTOP_DIR/virtuallive.desktop" 2>/dev/null || true
    chmod +x "$DESKTOP_DIR/virtuallive.desktop" 2>/dev/null || true
    command -v gio >/dev/null 2>&1 && gio set "$DESKTOP_DIR/virtuallive.desktop" metadata::trusted true >/dev/null 2>&1 || true
    say "Desktop shortcut: $DESKTOP_DIR/virtuallive.desktop"
fi

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$(dirname "$APP_DESKTOP")" >/dev/null 2>&1 || true
fi

# --- virtual audio cable -------------------------------------------------------
if [ "$DO_CABLE" = "1" ]; then
    if [ -x "$CABLE_SCRIPT" ]; then
        say "Configuring virtual audio cable (PipeWire/PulseAudio null-sink)…"
        "$CABLE_SCRIPT" || warn "Virtual cable setup failed — retry from the app: Install tab → Drivers."
    elif [ -f "$CABLE_SCRIPT" ]; then
        say "Configuring virtual audio cable (PipeWire/PulseAudio null-sink)…"
        bash "$CABLE_SCRIPT" || warn "Virtual cable setup failed — retry from the app: Install tab → Drivers."
    else
        warn "scripts/linux_virtual_cable.sh not found — configure the cable from the app (Install tab → Drivers)."
    fi
else
    say "Skipping virtual cable setup (--no-cable). Install it later from the app: Install tab → Drivers."
fi

# --- launch --------------------------------------------------------------------
if [ "$DO_LAUNCH" = "1" ]; then
    say "Starting VirtualLive…"
    cd "$INSTALL_DIR"
    nohup "$INSTALL_DIR/runtime/python/bin/python3" "$INSTALL_DIR/app.py" >/dev/null 2>&1 &
    disown 2>/dev/null || true
    say "Started (PID $!). First run: open the Install tab (Установка) to download models and sign in to Colab."
else
    say "Done. Start VirtualLive from the application menu, or:"
    say "  $INSTALL_DIR/runtime/python/bin/python3 $INSTALL_DIR/app.py"
fi
