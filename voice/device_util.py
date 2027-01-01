# -*- coding: utf-8 -*-
"""Cross-platform audio device helpers shared by the voice UI and clients.

The launcher stores a *device spec* string for the microphone and the output:

  * Windows: ``"<name>@MME"`` (MME is the most compatible capture API for USB
    headsets; full names are restored because MME truncates them to 31 chars);
  * macOS / Linux: a plain PortAudio device name (or an index, or
    ``"<name>@<API>"`` if the user wants a specific host API).

``resolve(spec, kind)`` maps any of those (and a bare index) to a PortAudio
device index.  ``list_inputs()`` / ``list_outputs()`` return the specs shown in
the comboboxes; on macOS/Linux every device is listed (the virtual cable name
is preferred for the output default).
"""
from __future__ import annotations

import os
import sys

IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")

_HERE = os.path.dirname(os.path.abspath(__file__))
_WS = os.path.dirname(_HERE)

# Defaults per platform (kept in sync with vl.plat, without requiring vl/).
_OUT_HINTS = {
    "win32": ("CABLE Input", "VB-Audio Virtual Cable", "VB-CABLE"),
    "darwin": ("BlackHole 2ch", "BlackHole"),
    "linux": ("VirtualLive_Cable", "virtuallive_cable", "VirtualLive Cable"),
}
_IN_HINTS = {
    "win32": ("CABLE Output", "VB-Audio Virtual Cable", "VB-CABLE"),
    "darwin": ("BlackHole 2ch", "BlackHole"),
    "linux": ("VirtualLive_Cable", "virtuallive_cable", "VirtualLive Cable"),
}
_OUT_DEFAULT = {
    "win32": "CABLE Input (VB-Audio Virtual Cable)",
    "darwin": "BlackHole 2ch",
    "linux": "VirtualLive_Cable",
}
_IN_DEFAULT = {
    "win32": "Микрофон (3- USB PnP Audio Device)",
    "darwin": "",
    "linux": "",
}


def _plat_key() -> str:
    if IS_WIN:
        return "win32"
    if IS_MAC:
        return "darwin"
    return "linux"


def virtual_output_hints() -> tuple[str, ...]:
    """Substrings that identify the virtual cable the converted voice goes to."""
    try:
        if _WS not in sys.path:
            sys.path.insert(0, _WS)
        from vl.plat import virtual_output_hints as _h  # noqa: PLC0415
        return tuple(_h())
    except Exception:  # noqa: BLE001
        return _OUT_HINTS[_plat_key()]


def virtual_input_hints() -> tuple[str, ...]:
    """Substrings that identify the virtual microphone the user picks in games."""
    try:
        if _WS not in sys.path:
            sys.path.insert(0, _WS)
        from vl.plat import virtual_input_hints as _h  # noqa: PLC0415
        return tuple(_h())
    except Exception:  # noqa: BLE001
        return _IN_HINTS[_plat_key()]


def default_out_spec() -> str:
    """Default output spec: RVC_OUT_DEV, else the virtual cable name for this OS."""
    env = (os.environ.get("RVC_OUT_DEV") or "").strip()
    if env:
        return env
    if IS_WIN:
        return _OUT_DEFAULT["win32"] + "@MME"
    return _OUT_DEFAULT[_plat_key()]


def default_mic_spec() -> str:
    """Default microphone spec: RVC_IN_DEV, else the OS default input ('' when none).

    On Windows the OS default input is returned as ``<name>@MME`` because MME is
    the most compatible capture API for USB headsets.
    """
    env = (os.environ.get("RVC_IN_DEV") or "").strip()
    if env:
        return env
    try:
        import sounddevice as sd
        info = sd.query_devices(kind="input")
        name = str(info.get("name") or "")
        if IS_WIN and name:
            return name + "@MME"
        return name
    except Exception:  # noqa: BLE001
        return ""


def _api_name(apis, d) -> str:
    try:
        return str(apis[d["hostapi"]]["name"])
    except Exception:  # noqa: BLE001
        return ""


def _parse_spec(spec: str) -> tuple[str, str]:
    """'<name>@<API>' -> (name, API). API is uppercase, or '' when absent."""
    s = str(spec or "").strip()
    api = ""
    if "@" in s:
        s, api = s.rsplit("@", 1)
        s, api = s.strip(), api.strip().upper()
    return s, api


# --------------------------------------------------------------------------- #
# Linux: cpal/ALSA cannot see PulseAudio/PipeWire device names
# --------------------------------------------------------------------------- #
# The Rust client uses cpal, whose Linux host is ALSA.  ALSA only exposes PCM
# names such as ``default``, ``pulse``, ``pipewire`` or ``hw:CARD=...``; the
# friendly device names (``VirtualLive_Cable``, ``<sink>.monitor``, USB mic
# names, ...) come from the PulseAudio/PipeWire server.  Passing such a name
# straight to cpal fails with ``device not found``.  Map it to the ALSA
# ``pulse`` PCM and tell the PulseAudio client which device to use through
# PULSE_SINK (output) / PULSE_SOURCE (input).
_ALSA_PCM_NAMES = frozenset({
    "default", "sysdefault", "pulse", "pipewire", "null", "jack", "oss",
    "dmix", "dsnoop",
})
_ALSA_PCM_PREFIXES = (
    "hw:", "plughw:", "sysdefault:", "front:", "rear:", "center:", "lfe:",
    "side:", "surround", "iec958:", "spdif:", "hdmi:", "usbstream:", "dmix:",
    "dsnoop:", "softvol:", "default:",
)
# sounddevice's PulseAudio host API exposes these placeholders instead of a
# concrete device; they mean "PulseAudio default" (no PULSE_* override).
_PULSE_DEFAULT_ALIASES = frozenset({
    "default sink", "default source", "default output", "default input",
})


def is_alsa_pcm(spec: str) -> bool:
    """True when *spec* names an ALSA PCM that cpal can open directly."""
    s = str(spec or "").strip()
    if not s:
        return False
    s = s.split("@", 1)[0].strip().lower()
    return s in _ALSA_PCM_NAMES or s.startswith(_ALSA_PCM_PREFIXES)


def linux_client_device_map(in_spec: str, out_spec: str) -> tuple[str, str, dict[str, str]]:
    """Map Linux device specs to cpal/ALSA PCMs for the Rust client.

    Returns ``(in_dev, out_dev, env)``:

    * an ALSA PCM name (``default``, ``pulse``, ``hw:...``, ...) is passed
      through unchanged;
    * any other name (PulseAudio/PipeWire device, e.g. ``VirtualLive_Cable``,
      ``VirtualLive_Cable.monitor`` or a mic name) becomes the ALSA ``pulse``
      PCM, with ``PULSE_SOURCE`` (input) / ``PULSE_SINK`` (output) added to
      *env* so PulseAudio routes to the selected device;
    * sounddevice's ``Default Source`` / ``Default Sink`` placeholders and an
      empty input become the ``pulse`` PCM with the PulseAudio default device;
    * an empty output falls back to :func:`default_out_spec` (the virtual
      cable) and is mapped like any other PulseAudio name.

    Windows and macOS are not affected: callers only use this on Linux.
    """
    env: dict[str, str] = {}

    def strip_api(spec: str) -> str:
        """Drop a trailing '@<host API>' suffix, keeping names that contain '@'."""
        s = str(spec or "").strip()
        if "@" in s:
            base, api = s.rsplit("@", 1)
            if api.strip().upper() in ("ALSA", "PULSEAUDIO", "PULSE", "JACK", "OSS", "MME",
                                       "WASAPI", "DIRECTSOUND", "WDM-KS", "COREAUDIO"):
                s = base.strip()
        return s

    def one(spec: str, kind: str) -> str:
        raw = str(spec or "").strip()
        name = strip_api(raw)
        if not name and kind == "output":
            raw = default_out_spec()
            name = strip_api(raw)
        if not name:
            # Empty input: let the Pulse client pick the OS default source
            # (cpal's own default would be ALSA's "default" PCM, which is not
            # necessarily the PulseAudio default).
            return "pulse" if kind == "input" else raw
        if name.isdigit():
            # Bare sounddevice index -> resolve to a name so PulseAudio can
            # route it (cpal matches device names, not sounddevice indices).
            try:
                import sounddevice as sd  # noqa: PLC0415
                name = str(sd.query_devices(int(name)).get("name") or name)
            except Exception:  # noqa: BLE001
                return raw
        if is_alsa_pcm(name):
            return name
        if name.lower() in _PULSE_DEFAULT_ALIASES:
            return "pulse"
        if kind == "input":
            env["PULSE_SOURCE"] = name
        else:
            env["PULSE_SINK"] = name
        return "pulse"

    in_dev = one(in_spec, "input")
    out_dev = one(out_spec, "output")
    return in_dev, out_dev, env


def resolve(spec, kind: str = "input",
            prefer_apis: tuple[str, ...] | None = None) -> tuple[int | None, str]:
    """Map a device spec (name / name@API / index / None) to (index, display name).

    ``kind`` is ``"input"`` or ``"output"``; only devices with those channels
    are considered.  On Windows the original behaviour is kept (an explicit
    ``@MME`` selects MME; otherwise WASAPI is preferred on ties).  On macOS and
    Linux the spec is a plain name: exact match first, then substring, then the
    virtual-cable hint order for output devices.
    """
    import sounddevice as sd

    if spec is None or str(spec).strip() == "":
        try:
            info = sd.query_devices(kind=kind)
            idx = int(sd.default.device[0 if kind == "input" else 1])
            if idx is None or idx < 0:
                return None, "(default)"
            return idx, str(info.get("name") or "(default)")
        except Exception:  # noqa: BLE001
            return None, "(default)"
    if isinstance(spec, int) or str(spec).strip().isdigit():
        i = int(spec)
        info = sd.query_devices(i)
        return i, str(info.get("name") or i)
    name, api_want = _parse_spec(str(spec))
    apis = sd.query_hostapis()
    devs = sd.query_devices()
    key = name.lower().replace(" ", "")
    cands = []
    for i, d in enumerate(devs):
        if kind == "input" and d.get("max_input_channels", 0) <= 0:
            continue
        if kind == "output" and d.get("max_output_channels", 0) <= 0:
            continue
        api = _api_name(apis, d).upper()
        dn = str(d.get("name") or "")
        dn_key = dn.lower().replace(" ", "")
        # MME truncates device names to 31 chars: match either side's prefix too.
        if (not key) or (key in dn_key) or (dn_key[:24] and dn_key[:24] in key) \
                or (dn_key and key.startswith(dn_key)):
            cands.append((i, api, dn))
    if not cands:
        raise RuntimeError("device not found: %r (use --list-devices)" % (spec,))
    if api_want:
        exact = [c for c in cands if api_want == c[1][:len(api_want)]]
        if exact:
            cands = exact
    if IS_WIN:
        # MME is preferred when explicitly requested; otherwise WASAPI first on ties.
        if api_want and "MME" in api_want:
            cands.sort(key=lambda c: 0 if "MME" in c[1] else 1)
        else:
            wasapi = [c for c in cands if "WASAPI" in c[1]]
            cands = wasapi + [c for c in cands if c not in wasapi]
    else:
        hints = virtual_output_hints() if kind == "output" else ()
        try:
            default_idx = int(sd.default.device[0 if kind == "input" else 1])
        except Exception:  # noqa: BLE001
            default_idx = -1

        def rank(c):
            dn = c[2].lower()
            hint = 0 if any(h.lower() in dn for h in hints) else 1
            return (0 if c[0] == default_idx else 1, hint, len(c[2]), c[0])

        if not api_want:
            # exact name match wins, then ranked candidates
            exact_name = [c for c in cands if c[2].lower() == name.lower()]
            cands = (exact_name or sorted(cands, key=rank))
        else:
            cands.sort(key=rank)
    pick = cands[0]
    return pick[0], "%s (%s)" % (pick[2], pick[1]) if pick[1] else pick[2]


def _full_names(apis, devs) -> list[str]:
    return [str(d.get("name") or "") for d in devs
            if "MME" not in _api_name(apis, d)]


def _pretty(nm: str, full_names: list[str]) -> str:
    if len(nm) >= 30:
        for f in full_names:
            if f.startswith(nm) or (f[:30] and nm.startswith(f[:30])):
                return f
    return nm


def list_inputs() -> list[str]:
    """Device specs for the microphone combobox (cross-platform)."""
    import sounddevice as sd

    apis = sd.query_hostapis()
    devs = sd.query_devices()
    out: list[str] = []
    if IS_WIN:
        full = _full_names(apis, devs)
        for i, d in enumerate(devs):
            if "MME" not in _api_name(apis, d):
                continue
            if d.get("max_input_channels", 0) > 0:
                out.append("%s@MME" % _pretty(str(d.get("name") or ""), full))
        return out
    # macOS / Linux: every input device, default first
    try:
        default_idx = int(sd.default.device[0])
    except Exception:  # noqa: BLE001
        default_idx = -1
    rows = []
    for i, d in enumerate(devs):
        if d.get("max_input_channels", 0) > 0:
            rows.append((0 if i == default_idx else 1, i, str(d.get("name") or "")))
    rows.sort()
    for _r, _i, nm in rows:
        if nm and nm not in out:
            out.append(nm)
    return out


def list_outputs() -> list[str]:
    """Device specs for the output combobox (virtual cable preferred first)."""
    import sounddevice as sd

    apis = sd.query_hostapis()
    devs = sd.query_devices()
    out: list[str] = []
    if IS_WIN:
        full = _full_names(apis, devs)
        for i, d in enumerate(devs):
            if "MME" not in _api_name(apis, d):
                continue
            nm = _pretty(str(d.get("name") or ""), full)
            if d.get("max_output_channels", 0) > 0 and (
                    "CABLE Input" in nm or "USB PnP" in nm or "Dubbing" in nm
                    or "CABLE" in nm.upper()):
                out.append("%s@MME" % nm)
        return out
    hints = virtual_output_hints()
    try:
        default_idx = int(sd.default.device[1])
    except Exception:  # noqa: BLE001
        default_idx = -1
    rows = []
    for i, d in enumerate(devs):
        if d.get("max_output_channels", 0) <= 0:
            continue
        nm = str(d.get("name") or "")
        if not nm:
            continue
        is_virtual = any(h.lower() in nm.lower() for h in hints)
        rows.append((0 if is_virtual else 1, 0 if i == default_idx else 1, i, nm))
    rows.sort()
    for _v, _d, _i, nm in rows:
        if nm not in out:
            out.append(nm)
    return out


def preferred_mic(mics: list[str]) -> str:
    """Pick a sensible microphone from the list when nothing is selected.

    Prefers the OS default input device (matched by name, ignoring the @API
    suffix), then a common USB headset hint on Windows, then the first device.
    """
    if not mics:
        return ""
    try:
        import sounddevice as sd
        idx = int(sd.default.device[0])
        nm = str(sd.query_devices(idx).get("name") or "")
        if nm:
            for m in mics:
                base = m.split("@", 1)[0]
                if nm.lower() in base.lower() or base.lower() in nm.lower():
                    return m
    except Exception:  # noqa: BLE001
        pass
    if IS_WIN:
        for pref in ("USB PnP", "Dubbing Microphone"):
            hit = next((m for m in mics if pref.lower() in m.lower()), None)
            if hit:
                return hit
    return mics[0]


def preferred_output(outs: list[str]) -> str:
    """Pick the virtual cable output when present, else the first output."""
    if not outs:
        return ""
    hints = virtual_output_hints()
    for h in hints:
        hit = next((o for o in outs if h.lower() in o.lower()), None)
        if hit:
            return hit
    return outs[0]


__all__ = [
    "IS_WIN", "IS_MAC", "IS_LINUX",
    "virtual_output_hints", "virtual_input_hints",
    "default_out_spec", "default_mic_spec",
    "resolve", "list_inputs", "list_outputs", "preferred_mic", "preferred_output",
    "is_alsa_pcm", "linux_client_device_map",
]
