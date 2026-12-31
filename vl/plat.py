# -*- coding: utf-8 -*-
"""Small cross-platform helpers shared by the VirtualLive tabs."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import webbrowser

IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")

# Substrings that identify the *output* device (virtual cable) the client sends
# the converted voice to on each platform.
VIRTUAL_OUTPUT_HINTS = {
    "win32": ("CABLE Input", "VB-Audio Virtual Cable", "VB-CABLE"),
    "darwin": ("BlackHole 2ch", "BlackHole"),
    "linux": ("VirtualLive_Cable", "virtuallive_cable", "VirtualLive Cable"),
}

# Substrings identifying the virtual *microphone* the user selects in games /
# Discord (i.e. what they should pick as their input device).
VIRTUAL_INPUT_HINTS = {
    "win32": ("CABLE Output", "VB-Audio Virtual Cable", "VB-CABLE"),
    "darwin": ("BlackHole 2ch", "BlackHole"),
    "linux": ("VirtualLive_Cable", "virtuallive_cable", "VirtualLive Cable"),
}


def _hints(table: dict) -> tuple[str, ...]:
    if IS_WIN:
        return table["win32"]
    if IS_MAC:
        return table["darwin"]
    return table["linux"]


def virtual_output_hints() -> tuple[str, ...]:
    return _hints(VIRTUAL_OUTPUT_HINTS)


def virtual_input_hints() -> tuple[str, ...]:
    return _hints(VIRTUAL_INPUT_HINTS)


def virtual_cable_device_name() -> str:
    """Human-readable name of the virtual output device on this platform."""
    if IS_WIN:
        return "CABLE Input (VB-Audio Virtual Cable)"
    if IS_MAC:
        return "BlackHole 2ch"
    return "VirtualLive_Cable"


def open_path(path: str) -> None:
    """Open a folder/file with the system default application."""
    path = os.path.abspath(path)
    if IS_WIN:
        os.startfile(path)  # type: ignore[attr-defined]
    elif IS_MAC:
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


def open_url(url: str) -> None:
    try:
        webbrowser.open(url)
    except Exception:
        pass


def desktop_dir() -> str:
    """Best-effort user Desktop directory."""
    if IS_WIN:
        try:
            import ctypes
            from ctypes import wintypes

            buf = ctypes.create_unicode_buffer(wintypes.MAX_PATH)
            # CSIDL_DESKTOPDIRECTORY = 0x0010
            if ctypes.windll.shell32.SHGetFolderPathW(None, 0x0010, None, 0, buf) == 0:
                return buf.value
        except Exception:
            pass
    if IS_LINUX:
        try:
            out = subprocess.run(["xdg-user-dir", "DESKTOP"], capture_output=True, text=True, timeout=5)
            p = (out.stdout or "").strip()
            if p and os.path.isdir(p):
                return p
        except Exception:
            pass
    p = os.path.join(os.path.expanduser("~"), "Desktop")
    return p


def is_admin() -> bool:
    if IS_WIN:
        try:
            import ctypes
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False
    return hasattr(os, "geteuid") and os.geteuid() == 0


def hidden_kwargs() -> dict:
    """subprocess kwargs that avoid flashing a console window on Windows."""
    kw: dict = {}
    if IS_WIN:
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0
            kw["startupinfo"] = si
        except Exception:
            pass
    return kw


def which(name: str) -> str | None:
    return shutil.which(name)


__all__ = [
    "IS_WIN", "IS_MAC", "IS_LINUX",
    "virtual_output_hints", "virtual_input_hints", "virtual_cable_device_name",
    "open_path", "open_url", "desktop_dir", "is_admin", "hidden_kwargs", "which",
]
