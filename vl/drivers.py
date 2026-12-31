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
  created per user; no root required.
"""
from __future__ import annotations

import os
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


def virtual_cable_state() -> dict:
    """{'installed': bool, 'output': name-or-'', 'input': name-or-''}."""
    out_hints = plat.virtual_output_hints()
    in_hints = plat.virtual_input_hints()
    ins, outs = _audio_devices_via_sounddevice()
    out_name = next((n for n in outs if _has_hint([n], out_hints)), "")
    in_name = next((n for n in ins if _has_hint([n], in_hints)), "")

    if plat.IS_WIN:
        installed = bool(out_name or in_name) or _win_vbcable_registry() or os.path.isfile(
            r"C:\Program Files\VB\CABLE\VBCABLE_Setup_x64.exe"
        )
    elif plat.IS_MAC:
        installed = bool(out_name or in_name) or os.path.isdir(
            "/Library/Audio/Plug-Ins/HAL/BlackHole2ch.driver"
        ) or os.path.isdir("/Library/Audio/Plug-Ins/HAL/BlackHole.driver")
    else:
        installed = bool(out_name or in_name)
        if not installed:
            installed = os.path.isfile(_linux_pw_config())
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


def _linux_pw_config() -> str:
    return os.path.expanduser("~/.config/pipewire/pipewire.conf.d/" + PW_CONF_NAME)


PW_CONFIG_TEXT = """# VirtualLive virtual audio cable (PipeWire). Created by VirtualLive.
# Output device "VirtualLive_Cable" is used by VirtualLive for the converted voice;
# pick "VirtualLive_Cable" (monitor) as the microphone in games / Discord.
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
"""

PULSE_PA_LINE = "load-module module-null-sink sink_name=VirtualLive_Cable sink_properties=device.description=VirtualLive_Cable\n"


def _run(cmd: list[str], timeout: float = 20.0) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, ((r.stdout or "") + (r.stderr or "")).strip()
    except FileNotFoundError:
        return 127, "not found: %s" % cmd[0]
    except Exception as exc:  # noqa: BLE001
        return 1, repr(exc)


def install_linux_cable(progress: ProgressCb = None, log: LogCb = None,
                        cancel: CancelCb = None) -> dict:
    if not plat.IS_LINUX:
        return {"ok": False, "error": _tr("Установка кабеля PipeWire доступна только на Linux.")}
    home = os.path.expanduser("~")
    written: list[str] = []
    _log(log, "Создаю виртуальный кабель PipeWire/PulseAudio «%s»…", CABLE_NAME)

    # 1) PipeWire config (persistent, applies on next pipewire start and via reload)
    cfg = _linux_pw_config()
    os.makedirs(os.path.dirname(cfg), exist_ok=True)
    try:
        with open(cfg, "w", encoding="utf-8") as f:
            f.write(PW_CONFIG_TEXT)
        written.append(cfg)
        _log(log, "Записан %s", cfg)
    except Exception as exc:  # noqa: BLE001
        _log(log, "Не удалось записать конфиг PipeWire: %r", exc)

    # 2) Try to create it right now via pipewire tools or pactl
    created_now = False
    rc, out = _run(["pactl", "list", "short", "sinks"])
    if rc == 0:
        if CABLE_NAME not in out:
            rc2, out2 = _run(["pactl", "load-module", "module-null-sink",
                              "sink_name=" + CABLE_NAME,
                              "sink_properties=device.description=" + CABLE_NAME])
            _log(log, "pactl load-module: %s", out2 or rc2)
        else:
            _log(log, "Кабель уже виден в pactl.")
        # Make it persistent for PulseAudio sessions too.
        pa = os.path.join(home, ".config", "pulse", "default.pa")
        try:
            os.makedirs(os.path.dirname(pa), exist_ok=True)
            existing = open(pa, encoding="utf-8").read() if os.path.isfile(pa) else ""
            if "sink_name=VirtualLive_Cable" not in existing:
                with open(pa, "a", encoding="utf-8") as f:
                    f.write("\n# VirtualLive\n" + PULSE_PA_LINE)
                written.append(pa)
        except Exception:  # noqa: BLE001
            pass

    # 3) Restart pipewire user services so the null-sink config is loaded now.
    if shutil.which("systemctl"):
        for svc in ("pipewire-pulse", "pipewire", "wireplumber"):
            r, o = _run(["systemctl", "--user", "restart", svc], timeout=15)
            if r != 0:
                _log(log, "systemctl --user restart %s: %s", svc, (o or "недоступно")[:120])
    if not created_now:
        rc, out = _run(["pactl", "list", "short", "sinks"])
        if rc == 0 and CABLE_NAME in out:
            created_now = True

    # 4) Fallback: autostart entry that loads the pulse module on login.
    autostart = os.path.join(home, ".config", "autostart", "virtuallive-cable.desktop")
    try:
        os.makedirs(os.path.dirname(autostart), exist_ok=True)
        with open(autostart, "w", encoding="utf-8") as f:
            f.write(
                "[Desktop Entry]\nType=Application\nName=VirtualLive Cable\n"
                "Exec=sh -c \"pactl list short sinks | grep -q VirtualLive_Cable || "
                "pactl load-module module-null-sink sink_name=VirtualLive_Cable "
                "sink_properties=device.description=VirtualLive_Cable\"\n"
                "X-GNOME-Autostart-enabled=true\nNoDisplay=true\n"
            )
        written.append(autostart)
    except Exception:  # noqa: BLE001
        pass

    time.sleep(1.0)
    state = virtual_cable_state()
    ok = bool(state.get("installed"))
    if ok:
        _log(log, "Виртуальный кабель готов: выберите «%s» в VirtualLive и в игре/Discord.", CABLE_NAME)
        return {"ok": True, "already": False, "needs_reboot": False,
                "message": _tr("Виртуальный кабель «%s» создан. В приложении выберите его как выход, "
                               "а в игре/Discord — как микрофон.", CABLE_NAME),
                "written": written}
    _log(log, "Кабель пока не виден. Перезайдите в сессию или перезапустите PipeWire/PulseAudio.")
    return {"ok": False, "needs_reboot": False, "written": written,
            "error": _tr("Кабель записан в конфиг, но ещё не виден. Перезапустите PipeWire/PulseAudio "
                         "(или перезайдите в систему) и нажмите «Обновить».")}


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
]
