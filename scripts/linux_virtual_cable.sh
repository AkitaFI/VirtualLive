#!/usr/bin/env bash
# VirtualLive — Linux virtual audio cable setup (PipeWire null-sink + PulseAudio fallback).
#
# Creates a user-space virtual sink "VirtualLive_Cable":
#   * PipeWire: ~/.config/pipewire/pipewire.conf.d/50-virtuallive.conf
#     (loaded on login; also applied immediately by restarting user services)
#   * PulseAudio fallback: ~/.config/pulse/default.pa line + autostart entry
#     ~/.config/autostart/virtuallive-cable.desktop
#
# In VirtualLive choose "VirtualLive_Cable" as the voice OUTPUT device; in the
# game/Discord choose "VirtualLive_Cable" (monitor) as the microphone.
#
# No root required.  The app's Install tab → Drivers can also do this.
#
# Usage: scripts/linux_virtual_cable.sh [--quiet]
set -euo pipefail

QUIET=0
[ "${1:-}" = "--quiet" ] && QUIET=1
say() { [ "$QUIET" = "1" ] || printf '%s\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*" >&2; }

CABLE_NAME="VirtualLive_Cable"
CONF_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/pipewire/pipewire.conf.d"
CONF="$CONF_DIR/50-virtuallive.conf"
AUTOSTART_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/autostart"
AUTOSTART="$AUTOSTART_DIR/virtuallive-cable.desktop"
PULSE_PA="${XDG_CONFIG_HOME:-$HOME/.config}/pulse/default.pa"

mkdir -p "$CONF_DIR" "$AUTOSTART_DIR"

# 1) Persistent PipeWire null-sink (same content the app writes).
cat > "$CONF" <<'EOF'
# VirtualLive virtual audio cable (PipeWire). Created by VirtualLive.
# Output device "VirtualLive_Cable" is used by VirtualLive for the converted
# voice; pick "VirtualLive_Cable" (monitor) as the microphone in games/Discord.
context.objects = [
    { factory = adapter
      args = {
          factory.name     = support.null-audio-sink
          node.name        = "VirtualLive_Cable"
          node.description = "VirtualLive Virtual Cable"
          media.class      = "Audio/Duplex"
          object.linger    = true
          audio.position   = [ FL FR ]
          monitor.channel-volumes = true
      }
    }
]
EOF
say "Written $CONF"

# 2) PulseAudio fallback: load the null-sink on every PulseAudio start.
if [ -d "$(dirname "$PULSE_PA")" ] || command -v pulseaudio >/dev/null 2>&1; then
    mkdir -p "$(dirname "$PULSE_PA")"
    if ! grep -qs 'sink_name=VirtualLive_Cable' "$PULSE_PA" 2>/dev/null; then
        {
            printf '\n# VirtualLive virtual audio cable\n'
            printf 'load-module module-null-sink sink_name=VirtualLive_Cable sink_properties=device.description=VirtualLive_Cable\n'
        } >> "$PULSE_PA"
        say "Added module-null-sink to $PULSE_PA"
    fi
fi

# 3) Autostart fallback (also covers PulseAudio sessions without default.pa reload).
cat > "$AUTOSTART" <<'EOF'
[Desktop Entry]
Type=Application
Name=VirtualLive Cable
Comment=VirtualLive virtual audio cable (VirtualLive_Cable null-sink)
Exec=sh -c "pactl list short sinks 2>/dev/null | grep -q VirtualLive_Cable || pactl load-module module-null-sink sink_name=VirtualLive_Cable sink_properties=device.description=VirtualLive_Cable"
X-GNOME-Autostart-enabled=true
NoDisplay=true
EOF
say "Written $AUTOSTART"

# 4) Apply now: try pactl directly, then restart PipeWire user services.
if command -v pactl >/dev/null 2>&1; then
    if pactl list short sinks 2>/dev/null | grep -q "$CABLE_NAME"; then
        say "Cable already visible in pactl."
    else
        pactl load-module module-null-sink "sink_name=$CABLE_NAME" "sink_properties=device.description=$CABLE_NAME" >/dev/null 2>&1 \
            && say "Loaded null-sink via pactl." || warn "pactl load-module failed (will retry via PipeWire reload)."
    fi
fi

if command -v systemctl >/dev/null 2>&1; then
    for svc in pipewire-pulse pipewire wireplumber; do
        systemctl --user restart "$svc" >/dev/null 2>&1 || true
    done
    say "Restarted user PipeWire services (best effort)."
fi

# 5) Verify.
if command -v pactl >/dev/null 2>&1 && pactl list short sinks 2>/dev/null | grep -q "$CABLE_NAME"; then
    say "OK: virtual cable '$CABLE_NAME' is available."
    say "  VirtualLive: output device = $CABLE_NAME"
    say "  Game/Discord: microphone   = $CABLE_NAME (monitor)"
    exit 0
fi

warn "Cable is configured but not visible yet. Log out/in (or restart PipeWire/PulseAudio) and retry."
warn "You can also add it from VirtualLive: Install tab → Drivers."
exit 0
