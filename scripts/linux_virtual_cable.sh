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
#    media.class = "Audio/Sink": on PipeWire 1.6 / WirePlumber an "Audio/Duplex"
#    node is not exposed as a selectable sink/source.  A sink also creates the
#    "VirtualLive_Cable.monitor" source that games / Discord record from.
cat > "$CONF" <<'EOF'
# VirtualLive virtual audio cable (PipeWire). Created by VirtualLive.
# Output device "VirtualLive_Cable" is used by VirtualLive for the converted voice;
# pick "VirtualLive_Cable" (monitor) as the microphone in games / Discord.
# media.class = "Audio/Sink" (not "Audio/Duplex": PipeWire 1.6 / WirePlumber does
# not expose a Duplex node as a selectable sink/source).  A sink also creates the
# "VirtualLive_Cable.monitor" source that games / Discord record from.
context.objects = [
    { factory = adapter
      args = {
          factory.name     = support.null-audio-sink
          node.name        = "VirtualLive_Cable"
          node.description = "VirtualLive Virtual Cable"
          media.class      = "Audio/Sink"
          audio.channels   = 2
          audio.position   = [ FL FR ]
          object.linger    = true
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

cable_visible() {
    # pactl lists the node name (VirtualLive_Cable); wpctl shows the node
    # description ("VirtualLive Virtual Cable") plus the node name in some
    # versions, so accept either form.
    if command -v pactl >/dev/null 2>&1 && pactl list short sinks 2>/dev/null \
            | grep -Eq "$CABLE_NAME|VirtualLive Virtual Cable"; then
        return 0
    fi
    if command -v wpctl >/dev/null 2>&1 && XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}" \
            wpctl status 2>/dev/null | grep -Eq "$CABLE_NAME|VirtualLive Virtual Cable"; then
        return 0
    fi
    return 1
}

# 4) Apply now.  Reload/restart the user PipeWire services first so the config
#    sink is created; do not blindly load a second null-sink module (that
#    duplicates VirtualLive_Cable when the config is already active).
if cable_visible; then
    say "Cable already visible."
else
    reloaded=0
    if command -v systemctl >/dev/null 2>&1; then
        if systemctl --user restart pipewire pipewire-pulse wireplumber >/dev/null 2>&1; then
            reloaded=1
            say "Restarted user PipeWire services."
        fi
    fi
    if [ "$reloaded" != "1" ]; then
        # No user systemd bus: stop and relaunch the daemons (SIGHUP is not a
        # live reload — PipeWire 1.6 exits on SIGHUP).
        for proc in pipewire-pulse wireplumber pipewire; do
            pkill -x "$proc" >/dev/null 2>&1 || true
        done
        sleep 1
        for proc in pipewire wireplumber pipewire-pulse; do
            if command -v "$proc" >/dev/null 2>&1; then
                nohup "$proc" >/dev/null 2>&1 &
                disown 2>/dev/null || true
            fi
        done
        say "Restarted PipeWire daemons directly (best effort)."
    fi
    # WirePlumber may take a moment to publish the node after a restart.
    tries=0
    while [ "$tries" -lt 6 ] && ! cable_visible; do
        sleep 1
        tries=$((tries + 1))
    done
    if command -v pactl >/dev/null 2>&1 && ! cable_visible; then
        # PulseAudio-only session (no PipeWire config loading): load once.
        pactl load-module module-null-sink "sink_name=$CABLE_NAME" \
            "sink_properties=device.description=$CABLE_NAME" >/dev/null 2>&1 \
            && say "Loaded null-sink via pactl." \
            || warn "pactl load-module failed (config is still written for PipeWire/PulseAudio)."
        sleep 1
    fi
fi

# 5) Verify.
if cable_visible; then
    say "OK: virtual cable '$CABLE_NAME' is available."
    say "  VirtualLive: output device = $CABLE_NAME"
    say "  Game/Discord: microphone   = $CABLE_NAME (monitor)"
    exit 0
fi

warn "Cable is configured but not visible yet. Log out/in (or restart PipeWire/PulseAudio) and retry."
warn "You can also add it from VirtualLive: Install tab → Drivers."
exit 0
