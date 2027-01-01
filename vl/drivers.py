# -*- coding: utf-8 -*-
"""Virtual audio cable (driver) detection and installation per OS.

* Windows: VB-Audio Virtual Cable — official package downloaded from
  https://download.vb-audio.com/Download_CABLE/VBCABLE_Driver_Pack45.zip and
  installed by the author's own setup (elevated).  VirtualLive never bundles
  the VB-Cable files (license: may not be integrated into another installation
  procedure without the author's agreement).
* macOS: BlackHole 2ch — official .pkg downloaded from existential.audio and
  installed with ``installer`` (administrator privileges).
* Linux: a PipeWire/PulseAudio null-sink called ``VirtualLive_Cable`` is
  created per user; no root required.  The PipeWire config uses
  ``media.class = "Audio/Sink"`` (``Audio/Duplex`` is not exposed as a
  selectable sink/source on PipeWire 1.6 / WirePlumber), which gives the
  ``VirtualLive_Cable`` sink and its ``VirtualLive_Cable.monitor`` source.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from typing import Callable, Optional

from . import catalog, paths
from . import i18n
from . import plat
from . import downloads

ProgressCb = Optional[Callable[[int, Optional[int]], None]]
LogCb = Optional[Callable[[str], None]]
CancelCb = Optional[Callable[[], bool]]


def _tr(template: str, *args) -> str:
    """Translate a Russian producer string template, then format it."""
    return i18n.trf(template, *args)


def _log(log: LogCb, template: str, *args) -> None:
    if log:
        try:
            log(_tr(template, *args))
        except Exception:  # noqa: BLE001
            pass

# --------------------------------------------------------------------------- #
# detection
# --------------------------------------------------------------------------- #
def _win_vbcable_registry() -> bool:
    try:
        import winreg

        for root in (winreg.HKEY_LOCAL_MACHINE,):
            for sub in (r"SOFTWARE\VB-Audio\VBCABLE", r"SOFTWARE\WOW6432Node\VB-Audio\VBCABLE"):
                try:
                    winreg.OpenKey(root, sub).Close()
                    return True
                except OSError:
                    continue
    except Exception:  # noqa: BLE001
        pass
    return False


def _audio_devices_via_sounddevice() -> tuple[list[str], list[str]]:
    """(inputs, outputs) device names or ([], []) when sounddevice is absent."""
    try:
        import sounddevice as sd
    except Exception:  # noqa: BLE001
        return [], []
    ins: list[str] = []
    outs: list[str] = []
    try:
        apis = sd.query_hostapis()
        for d in sd.query_devices():
            api = apis[d["hostapi"]]["name"] if d.get("hostapi") is not None else ""
            name = "%s (%s)" % (d["name"], api) if api else d["name"]
            if d.get("max_input_channels", 0) > 0:
                ins.append(name)
            if d.get("max_output_channels", 0) > 0:
                outs.append(name)
    except Exception:  # noqa: BLE001
        return [], []
    return ins, outs


def _has_hint(names: list[str], hints: tuple[str, ...]) -> bool:
    low = [n.lower() for n in names]
    return any(any(h.lower() in n for h in hints) for n in low)


# --------------------------------------------------------------------------- #
# Linux: real device probing (PipeWire / PulseAudio / sounddevice / wpctl)
# --------------------------------------------------------------------------- #
def _run(cmd: list[str], timeout: float = 20.0) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()
    except FileNotFoundError:
        return 127, "not found: %s" % cmd[0]
    except Exception as exc:  # noqa: BLE001
        return 1, repr(exc)


def _linux_config_home() -> str:
    return os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")


def _linux_pw_config() -> str:
    return os.path.join(_linux_config_home(), "pipewire", "pipewire.conf.d", PW_CONF_NAME)


def _linux_pulse_default_pa() -> str:
    return os.path.join(_linux_config_home(), "pulse", "default.pa")


def _linux_autostart_file() -> str:
    return os.path.join(_linux_config_home(), "autostart", "virtuallive-cable.desktop")


def _name_matches_linux_cable(name: str, hints: tuple[str, ...]) -> bool:
    """True when *name* identifies the VirtualLive cable.

    Direct substring hints (``VirtualLive_Cable``, ``VirtualLive Cable``) are
    checked first; wireplumber's ``wpctl`` only prints the node *description*
    ("VirtualLive Virtual Cable"), so also accept names containing every
    alphanumeric token of a hint.
    """
    low = str(name or "").lower()
    if not low:
        return False
    if any(h.lower() in low for h in hints):
        return True
    low_tokens = set(re.split(r"[^a-z0-9]+", low)) - {""}
    for h in hints:
        toks = [t for t in re.split(r"[^a-z0-9]+", h.lower()) if t]
        if toks and all(t in low_tokens for t in toks):
            return True
    return False


def _linux_pactl_names(kind: str) -> Optional[list[str]]:
    """Names from ``pactl list short <kind>`` or None when pactl is unusable."""
    rc, out = _run(["pactl", "list", "short", kind], timeout=4.0)
    if rc != 0:
        return None
    names: list[str] = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[1].strip():
            names.append(parts[1].strip())
    return names


def _linux_sounddevice_names() -> Optional[tuple[list[str], list[str]]]:
    """Raw PortAudio (PulseAudio/ALSA) device names, or None when unavailable."""
    try:
        import sounddevice as sd
    except Exception:  # noqa: BLE001
        return None
    ins: list[str] = []
    outs: list[str] = []
    try:
        for d in sd.query_devices():
            nm = str(d.get("name") or "")
            if not nm:
                continue
            if d.get("max_input_channels", 0) > 0:
                ins.append(nm)
            if d.get("max_output_channels", 0) > 0:
                outs.append(nm)
    except Exception:  # noqa: BLE001
        return None
    return ins, outs


def _linux_pw_cli_nodes() -> list[tuple[str, str]]:
    """(node.name, media.class) from ``pw-cli ls Node``; [] when unavailable."""
    rc, out = _run(["pw-cli", "ls", "Node"], timeout=4.0)
    if rc != 0 or "node.name" not in out:
        return []
    nodes: list[tuple[str, str]] = []
    for block in re.split(r"(?m)^\s*id\s+\d+,\s*type\s+", out)[1:]:
        m_name = re.search(r'node\.name\s*=\s*"([^"]+)"', block)
        m_cls = re.search(r'media\.class\s*=\s*"([^"]+)"', block)
        if m_name:
            nodes.append((m_name.group(1), m_cls.group(1) if m_cls else ""))
    return nodes


def _linux_wpctl_names() -> Optional[tuple[list[str], list[str]]]:
    """(sink descriptions, source descriptions) from ``wpctl status``."""
    rc, out = _run(["wpctl", "status"], timeout=4.0)
    if rc != 0:
        return None
    sinks: list[str] = []
    sources: list[str] = []
    section = ""
    for line in out.splitlines():
        # wpctl draws the tree with box characters: "│  ├─ Sinks:" etc.
        s = line.strip().strip("│├└─ ").strip()
        if s == "Sinks:":
            section = "sink"
            continue
        if s == "Sources:":
            section = "source"
            continue
        if s in ("Devices:", "Filters:", "Streams:", "Clients:") or s.startswith("Video") \
                or s.startswith("Settings") or s.startswith("PipeWire"):
            section = ""
            continue
        if section not in ("sink", "source"):
            continue
        m = re.match(r"^\*?\s*(\d+)\.\s+(.+?)(?:\s+\[|$)", s)
        if not m:
            continue
        name = m.group(2).strip()
        if section == "sink":
            sinks.append(name)
        else:
            sources.append(name)
    return sinks, sources


def _linux_cable_probe() -> tuple[bool, str]:
    """Check the running audio server(s) for a real VirtualLive_Cable device.

    Returns ``(visible, via)`` where *via* names the tool that saw it
    (``pactl``, ``sounddevice``, ``pw-cli`` or ``wpctl``).  Any probe may
    succeed: on WSL/WSLg ``pactl`` can talk to the WSLg PulseAudio server while
    PipeWire runs separately, so a negative from one tool is not conclusive.
    """
    out_hints = plat.virtual_output_hints()
    in_hints = plat.virtual_input_hints()

    sinks = _linux_pactl_names("sinks")
    sources = _linux_pactl_names("sources")
    if sinks is not None:
        if (any(_name_matches_linux_cable(n, out_hints) for n in sinks)
                or any(_name_matches_linux_cable(n, in_hints) for n in (sources or []))):
            return True, "pactl"

    sd = _linux_sounddevice_names()
    if sd is not None:
        ins, outs = sd
        if (any(_name_matches_linux_cable(n, out_hints) for n in outs)
                or any(_name_matches_linux_cable(n, in_hints) for n in ins)):
            return True, "sounddevice"

    for name, media_class in _linux_pw_cli_nodes():
        if media_class == "Audio/Sink" and _name_matches_linux_cable(name, out_hints):
            return True, "pw-cli"
        if media_class == "Audio/Source" and _name_matches_linux_cable(name, in_hints):
            return True, "pw-cli"

    wp = _linux_wpctl_names()
    if wp is not None:
        wsinks, wsources = wp
        if (any(_name_matches_linux_cable(n, out_hints) for n in wsinks)
                or any(_name_matches_linux_cable(n, in_hints) for n in wsources)):
            return True, "wpctl"
    return False, ""


def _linux_cable_configured() -> str:
    """Path of an existing VirtualLive cable config, or '' when none is written."""
    cfg = _linux_pw_config()
    try:
        if os.path.isfile(cfg):
            with open(cfg, encoding="utf-8", errors="replace") as f:
                text = f.read()
            if CABLE_NAME in text:
                return cfg
    except Exception:  # noqa: BLE001
        pass
    pa = _linux_pulse_default_pa()
    try:
        if os.path.isfile(pa):
            with open(pa, encoding="utf-8", errors="replace") as f:
                if "sink_name=" + CABLE_NAME in f.read():
                    return pa
    except Exception:  # noqa: BLE001
        pass
    return ""


def _linux_cable_state() -> dict:
    """Linux cable state: ``installed`` only when the device is really visible.

    Extra keys (ignored by older callers): ``configured`` (a config exists),
    ``status`` (``visible`` / ``configured`` / ``missing``), ``via`` (which
    probe saw the device) and ``config`` (path when configured).
    """
    visible, via = _linux_cable_probe()
    cfg = _linux_cable_configured()
    cable_out = CABLE_NAME
    cable_in = CABLE_NAME + ".monitor"
    if visible:
        return {"installed": True, "output": cable_out, "input": cable_in,
                "configured": bool(cfg), "visible": True, "via": via,
                "config": cfg, "status": "visible"}
    if cfg:
        # Config exists but no running audio server exposes the device yet:
        # not usable by the app, so installed stays False while `configured`
        # tells the caller the setup step was already done.
        return {"installed": False, "output": "", "input": "",
                "configured": True, "visible": False, "via": "",
                "config": cfg, "status": "configured"}
    return {"installed": False, "output": "", "input": "",
            "configured": False, "visible": False, "via": "",
            "config": "", "status": "missing"}


def virtual_cable_state() -> dict:
    """{'installed': bool, 'output': name-or-'', 'input': name-or-''}.

    On Linux ``installed`` means the device is actually present in the running
    PipeWire/PulseAudio server; ``configured``/``status``/``via``/``config``
    are extra diagnostic fields (see :func:`_linux_cable_state`).
    """
    out_hints = plat.virtual_output_hints()
    in_hints = plat.virtual_input_hints()

    if plat.IS_LINUX:
        return _linux_cable_state()

    ins, outs = _audio_devices_via_sounddevice()
    out_name = next((n for n in outs if _has_hint([n], out_hints)), "")
    in_name = next((n for n in ins if _has_hint([n], in_hints)), "")

    if plat.IS_WIN:
        installed = bool(out_name or in_name) or _win_vbcable_registry() or os.path.isfile(
            r"C:\Program Files\VB\CABLE\VBCABLE_Setup_x64.exe"
        )
    else:
        installed = bool(out_name or in_name) or os.path.isdir(
            "/Library/Audio/Plug-Ins/HAL/BlackHole2ch.driver"
        ) or os.path.isdir("/Library/Audio/Plug-Ins/HAL/BlackHole.driver")
    return {"installed": installed, "output": out_name, "input": in_name}


def virtual_cable_installed() -> bool:
    return bool(virtual_cable_state().get("installed"))


# --------------------------------------------------------------------------- #
# Windows: VB-Cable (official package, elevated setup)
# --------------------------------------------------------------------------- #
def _run_elevated_and_wait(exe: str, params: str = "", timeout: float = 900.0) -> int:
    """Run an .exe with UAC elevation (ShellExecuteW 'runas') and wait."""
    import ctypes
    from ctypes import wintypes

    shell32 = ctypes.windll.shell32
    shell32.ShellExecuteW.restype = wintypes.HINSTANCE
    ret = shell32.ShellExecuteW(None, "runas", exe, params, os.path.dirname(exe), 1)
    if int(ret) <= 32:  # SE_ERR_ACCESSDENIED etc.
        return 5
    # Let the setup process start, then wait for it to exit.
    # ShellExecuteW does not give us a process handle; wait by polling for the
    # known process name (and its child MSI/DPInst helpers) to disappear.
    names = {os.path.basename(exe).lower(), "vbcable_setup_x64.exe", "vbcable_setup.exe"}
    time.sleep(2.0)
    t0 = time.time()
    seen = False
    while time.time() - t0 < timeout:
        alive = False
        try:
            out = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True, timeout=15
            ).stdout
            for line in out.splitlines():
                parts = [p.strip('"') for p in line.split('","')]
                if parts and parts[0].lower() in names:
                    alive = True
                    seen = True
                    break
        except Exception:  # noqa: BLE001
            pass
        if seen and not alive:
            return 0
        time.sleep(2.0)
    return 0 if seen else 1


def install_vbcable(progress: ProgressCb = None, log: LogCb = None,
                    cancel: CancelCb = None) -> dict:
    """Download the official VB-Cable package and run the author's setup."""
    if virtual_cable_installed():
        _log(log, "VB-Cable уже установлен — установка не требуется.")
        return {"ok": True, "already": True, "needs_reboot": False,
                "message": _tr("VB-Cable уже установлен.")}
    work = os.path.join(paths.CACHE_DIR, "vbcable")
    os.makedirs(work, exist_ok=True)
    zpath = os.path.join(work, "VBCABLE_Driver_Pack45.zip")
    _log(log, "Скачиваю официальный пакет VB-Cable с vb-audio.com…")
    try:
        downloads.download(catalog.VBCABLE["url"], zpath,
                           expected_size=catalog.VBCABLE.get("size"),
                           expected_sha256=catalog.VBCABLE.get("sha256"),
                           progress=progress, cancel=cancel, timeout=60, retries=3)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": _tr("Не удалось скачать VB-Cable: %s", exc),
                "message": _tr("Скачайте вручную: %s", catalog.VBCABLE["page"])}
    _log(log, "Распаковываю пакет…")
    try:
        downloads.safe_extract_zip(zpath, work, progress=progress, cancel=cancel)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": _tr("Не удалось распаковать VB-Cable: %s", exc)}
    exe = os.path.join(work, "VBCABLE_Setup_x64.exe")
    if not os.path.isfile(exe):
        exe = os.path.join(work, "VBCABLE_Setup.exe")
    if not os.path.isfile(exe):
        return {"ok": False, "error": _tr("В пакете VB-Cable не найден установщик.")}
    _log(log, "Запускаю официальный установщик VB-Cable (нужно подтвердить UAC)…")
    rc = _run_elevated_and_wait(exe, timeout=900)
    if rc != 0:
        return {"ok": False, "error": _tr("Установщик VB-Cable не был запущен (код %s).", rc),
                "message": _tr("Можно установить позже из вкладки «Установка».")}
    time.sleep(2.0)
    state = virtual_cable_state()
    ok = bool(state.get("installed"))
    _log(log, "VB-Cable установлен." if ok else "Установщик завершился; проверьте звуковые устройства после перезагрузки.")
    return {"ok": ok, "already": False, "needs_reboot": True,
            "message": _tr("VB-Cable установлен. Для активации драйвера нужна перезагрузка компьютера.")}


# --------------------------------------------------------------------------- #
# macOS: BlackHole 2ch
# --------------------------------------------------------------------------- #
def _macos_install_pkg(pkg: str, log: LogCb = None) -> int:
    script = 'do shell script "/usr/sbin/installer -pkg %s -target /" with administrator privileges' % (
        pkg.replace('"', '\\"')
    )
    try:
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=900)
        return r.returncode
    except Exception as exc:  # noqa: BLE001
        _log(log, "osascript: %r", exc)
        return 1


def install_blackhole(progress: ProgressCb = None, log: LogCb = None,
                      cancel: CancelCb = None) -> dict:
    if virtual_cable_installed():
        _log(log, "BlackHole уже установлен — установка не требуется.")
        return {"ok": True, "already": True, "needs_reboot": False,
                "message": _tr("BlackHole уже установлен.")}
    if not plat.IS_MAC:
        return {"ok": False, "error": _tr("Установка BlackHole доступна только на macOS.")}
    work = os.path.join(paths.CACHE_DIR, "blackhole")
    os.makedirs(work, exist_ok=True)
    pkg = os.path.join(work, "BlackHole2ch-%s.pkg" % catalog.BLACKHOLE["version"])
    _log(log, "Скачиваю BlackHole 2ch с existential.audio…")
    try:
        downloads.download(catalog.BLACKHOLE["url"], pkg, progress=progress,
                           cancel=cancel, timeout=60, retries=3)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": _tr("Не удалось скачать BlackHole: %s", exc),
                "message": _tr("Скачайте вручную: %s", catalog.BLACKHOLE["page"])}
    _log(log, "Устанавливаю BlackHole (потребуется пароль администратора)…")
    rc = _macos_install_pkg(pkg, log=log)
    if rc != 0:
        return {"ok": False, "error": _tr("Установка BlackHole отменена или не удалась (код %s).", rc)}
    # Restart CoreAudio so the new device appears immediately.
    try:
        subprocess.run(
            ["osascript", "-e", 'do shell script "killall coreaudiod" with administrator privileges'],
            capture_output=True, timeout=60,
        )
    except Exception:  # noqa: BLE001
        pass
    time.sleep(2.0)
    ok = virtual_cable_installed()
    return {"ok": ok, "already": False, "needs_reboot": False,
            "message": _tr("BlackHole установлен. Перезапустите VirtualLive, если устройство не появилось в списке.")}


# --------------------------------------------------------------------------- #
# Linux: PipeWire / PulseAudio null-sink
# --------------------------------------------------------------------------- #
PW_CONF_NAME = "50-virtuallive.conf"
CABLE_NAME = "VirtualLive_Cable"


PW_CONFIG_TEXT = """# VirtualLive virtual audio cable (PipeWire). Created by VirtualLive.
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
"""

PULSE_PA_LINE = "load-module module-null-sink sink_name=VirtualLive_Cable sink_properties=device.description=VirtualLive_Cable\n"


def _linux_reload_pipewire(log: LogCb = None) -> bool:
    """Restart the user PipeWire stack so a newly written config is loaded.

    ``systemctl --user restart pipewire pipewire-pulse wireplumber`` is tried
    first.  When systemd user services are unavailable (or the restart fails),
    fall back to terminating the daemons and spawning them again — ``pkill
    -HUP pipewire`` is *not* a live reload: PipeWire 1.6 exits on SIGHUP.
    Returns True when a restart was attempted/succeeded.
    """
    restarted = False
    if shutil.which("systemctl"):
        rc, out = _run(
            ["systemctl", "--user", "restart", "pipewire", "pipewire-pulse", "wireplumber"],
            timeout=20,
        )
        if rc == 0:
            restarted = True
            _log(log, "systemctl --user restart pipewire pipewire-pulse wireplumber: ok")
        else:
            _log(log, "systemctl --user restart %s: %s", "pipewire", (out or "недоступно")[:160])
    if restarted:
        return True
    # Fallback for sessions without a user systemd bus: stop, then relaunch
    # detached (pipewire first, then wireplumber + pipewire-pulse).
    stopped = False
    for proc in ("pipewire-pulse", "wireplumber", "pipewire"):
        r, o = _run(["pkill", "-x", proc], timeout=5)
        if r == 0:
            stopped = True
        else:
            _log(log, "pkill -x %s: %s", proc, (o or "not running")[:120])
    if stopped:
        time.sleep(0.5)
    for proc in ("pipewire", "wireplumber", "pipewire-pulse"):
        if not shutil.which(proc):
            _log(log, "restart %s: not found", proc)
            continue
        try:
            subprocess.Popen(
                [proc],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            restarted = True
        except Exception as exc:  # noqa: BLE001
            _log(log, "restart %s: %r", proc, exc)
    return restarted


def install_linux_cable(progress: ProgressCb = None, log: LogCb = None,
                        cancel: CancelCb = None) -> dict:
    if not plat.IS_LINUX:
        return {"ok": False, "error": _tr("Установка кабеля PipeWire доступна только на Linux.")}
    written: list[str] = []
    _log(log, "Создаю виртуальный кабель PipeWire/PulseAudio «%s»…", CABLE_NAME)

    # 1) PipeWire config (persistent; picked up by the reload/restart below).
    cfg = _linux_pw_config()
    os.makedirs(os.path.dirname(cfg), exist_ok=True)
    try:
        with open(cfg, "w", encoding="utf-8") as f:
            f.write(PW_CONFIG_TEXT)
        written.append(cfg)
        _log(log, "Записан %s", cfg)
    except Exception as exc:  # noqa: BLE001
        _log(log, "Не удалось записать конфиг PipeWire: %r", exc)

    # 2) PulseAudio fallback: load the null-sink on every PulseAudio start.
    pa = _linux_pulse_default_pa()
    try:
        os.makedirs(os.path.dirname(pa), exist_ok=True)
        existing = open(pa, encoding="utf-8").read() if os.path.isfile(pa) else ""
        if "sink_name=" + CABLE_NAME not in existing:
            with open(pa, "a", encoding="utf-8") as f:
                f.write("\n# VirtualLive\n" + PULSE_PA_LINE)
            written.append(pa)
            _log(log, "Записан %s", pa)
    except Exception:  # noqa: BLE001
        pass

    # 3) Autostart fallback (covers PulseAudio sessions without default.pa reload).
    autostart = _linux_autostart_file()
    try:
        os.makedirs(os.path.dirname(autostart), exist_ok=True)
        with open(autostart, "w", encoding="utf-8") as f:
            f.write(
                "[Desktop Entry]\nType=Application\nName=VirtualLive Cable\n"
                "Comment=VirtualLive virtual audio cable (VirtualLive_Cable null-sink)\n"
                "Exec=sh -c \"pactl list short sinks 2>/dev/null | grep -q VirtualLive_Cable || "
                "pactl load-module module-null-sink sink_name=VirtualLive_Cable "
                "sink_properties=device.description=VirtualLive_Cable\"\n"
                "X-GNOME-Autostart-enabled=true\nNoDisplay=true\n"
            )
        written.append(autostart)
    except Exception:  # noqa: BLE001
        pass

    # 4) Apply now.  First reload/restart PipeWire so the config sink appears.
    #    Do NOT blindly ``pactl load-module`` before that: if PipeWire is not
    #    (re)started, loading a module on a PulseAudio server only creates a
    #    duplicate/untracked sink; if the config is already active, loading a
    #    second null-sink duplicates "VirtualLive_Cable" in pactl.
    state = virtual_cable_state()
    if state.get("installed"):
        _log(log, "Кабель уже виден в pactl.")
    else:
        reloaded = _linux_reload_pipewire(log)
        if reloaded:
            # WirePlumber may take a moment to publish the new node.
            for _ in range(6):
                time.sleep(0.75)
                state = virtual_cable_state()
                if state.get("installed"):
                    break
        if not state.get("installed") and shutil.which("pactl"):
            # Fallback for PulseAudio-only sessions (no PipeWire config dir
            # is read): load the null-sink module once.
            rc, out = _run(["pactl", "list", "short", "sinks"], timeout=5)
            if rc == 0 and CABLE_NAME not in out:
                rc2, out2 = _run(["pactl", "load-module", "module-null-sink",
                                  "sink_name=" + CABLE_NAME,
                                  "sink_properties=device.description=" + CABLE_NAME],
                                 timeout=10)
                _log(log, "pactl load-module: %s", out2 or rc2)
                time.sleep(0.5)
                state = virtual_cable_state()

    ok = bool(state.get("installed"))
    if ok:
        _log(log, "Виртуальный кабель готов: выберите «%s» в VirtualLive и в игре/Discord.", CABLE_NAME)
        return {"ok": True, "already": False, "needs_reboot": False,
                "message": _tr("Виртуальный кабель «%s» создан. В приложении выберите его как выход, "
                               "а в игре/Discord — как микрофон.", CABLE_NAME),
                "written": written, "state": state}
    configured = bool(state.get("configured"))
    _log(log, "Кабель пока не виден. Перезайдите в сессию или перезапустите PipeWire/PulseAudio.")
    if configured:
        err = _tr("Кабель записан в конфиг, но ещё не виден. Перезапустите PipeWire/PulseAudio "
                  "(или перезайдите в систему) и нажмите «Обновить».")
    else:
        err = _tr("Кабель пока не виден. Перезайдите в сессию или перезапустите PipeWire/PulseAudio.")
    return {"ok": False, "needs_reboot": False, "written": written, "state": state,
            "error": err}


def install_virtual_cable(progress: ProgressCb = None, log: LogCb = None,
                          cancel: CancelCb = None) -> dict:
    """Install the virtual audio cable for the current OS."""
    if plat.IS_WIN:
        return install_vbcable(progress, log, cancel)
    if plat.IS_MAC:
        return install_blackhole(progress, log, cancel)
    return install_linux_cable(progress, log, cancel)


__all__ = [
    "virtual_cable_state", "virtual_cable_installed", "install_virtual_cable",
    "install_vbcable", "install_blackhole", "install_linux_cable",
    "PW_CONFIG_TEXT", "PULSE_PA_LINE",
]
