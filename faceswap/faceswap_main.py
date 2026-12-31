# -*- coding: utf-8 -*-
"""VirtualLive · Face Swap — standalone entry point.

Normally the Face Swap tab runs inside the VirtualLive shell (``app.py`` /
``vl/shell.py``).  This file is for running the module on its own without the
shell:

    python faceswap\\faceswap_main.py            (with console)
    pythonw faceswap\\faceswap_main.py           (no console, Windows)

Window: "VirtualLive · Face Swap" (English default) / "VirtualLive · Замена
лиц" (Russian).  Inside is ``FaceSwapTab`` (the same tab the shell embeds).
Closing the window calls ``tab.shutdown()``.
"""
from __future__ import annotations

import os
import sys
import time
import traceback

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(BASE_DIR)
for _p in (BASE_DIR, _ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from vl import i18n, theme  # noqa: E402

WINDOW_TITLE_RU = "VirtualLive · Замена лиц"
WINDOW_TITLE_EN = "VirtualLive · Face Swap"
APP_NAME = "VirtualLive"


def _title() -> str:
    return i18n.tr(WINDOW_TITLE_RU)


def _install_excepthook() -> None:
    """Write unhandled errors to logs/error.log and show them in a message box."""
    log_path = os.path.join(BASE_DIR, "logs", "error.log")

    def hook(exc_type, exc, tb):
        text = "".join(traceback.format_exception(exc_type, exc, tb))
        try:
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n")
                fh.write(text)
        except Exception:
            pass
        try:
            import tkinter.messagebox as mb
            mb.showerror(
                i18n.tr("VirtualLive — ошибка"),
                i18n.tr("Произошла непредвиденная ошибка:\n\n%s\n\nПодробности: %s",
                        exc, log_path),
            )
        except Exception:
            print(text, file=sys.stderr)

    sys.excepthook = hook


def _set_windows_app_id() -> None:
    """Give the standalone window its own taskbar identity (Windows only)."""
    if not sys.platform.startswith("win"):
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("VirtualLive.FaceSwap")
    except Exception:
        pass


def main() -> int:
    _install_excepthook()
    try:
        import customtkinter as ctk

        # Import AFTER the excepthook so load errors are logged too.
        from fs_tab import BG, FaceSwapTab

        _set_windows_app_id()
        theme.apply_ctk_theme()

        root = ctk.CTk(fg_color=BG)
        root.title(_title())
        root.geometry("1220x820")
        root.minsize(1080, 740)
        try:
            ico = os.path.join(BASE_DIR, "faceswap.ico")
            if os.path.isfile(ico) and sys.platform.startswith("win"):
                root.iconbitmap(ico)
            elif os.path.isfile(os.path.join(BASE_DIR, "faceswap_icon.png")):
                from PIL import Image as _PILImage
                from PIL import ImageTk as _ImageTk
                png = os.path.join(BASE_DIR, "faceswap_icon.png")
                icon = _PILImage.open(png).convert("RGBA")
                root._icon_photo = _ImageTk.PhotoImage(icon)  # keep a reference
                root.iconphoto(True, root._icon_photo)
        except Exception:
            pass

        tab = FaceSwapTab(root)
        tab.pack(fill="both", expand=True)

        def _on_lang(lang: str) -> None:
            try:
                root.title(_title())
            except Exception:
                pass

        i18n.on_change(_on_lang)

        def _close() -> None:
            try:
                i18n.off_change(_on_lang)
            except Exception:
                pass
            try:
                tab.shutdown()
            except Exception:
                pass
            try:
                root.destroy()
            except Exception:
                pass

        root.protocol("WM_DELETE_WINDOW", _close)
        root.mainloop()
        return 0
    except Exception:
        text = traceback.format_exc()
        try:
            os.makedirs(os.path.join(BASE_DIR, "logs"), exist_ok=True)
            with open(os.path.join(BASE_DIR, "logs", "error.log"), "a", encoding="utf-8") as fh:
                fh.write("\n===== startup failure =====\n" + text)
        except Exception:
            pass
        try:
            import tkinter.messagebox as mb
            mb.showerror(i18n.tr("VirtualLive — ошибка запуска"), text[-1800:])
        except Exception:
            print(text, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
