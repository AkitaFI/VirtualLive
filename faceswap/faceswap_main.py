# -*- coding: utf-8 -*-
"""VirtualLive · Замена лиц — отдельная точка входа (standalone).

Обычно вкладка «Замена лиц» запускается внутри оболочки VirtualLive
(``app.py`` / ``vl/shell.py``). Этот файл нужен для автономного запуска и
отладки модуля без оболочки:

    python faceswap\\faceswap_main.py            (с консолью)
    pythonw faceswap\\faceswap_main.py           (без консоли, Windows)

Окно: «VirtualLive · Замена лиц», внутри — ``FaceSwapTab`` (та же вкладка,
что встраивает оболочка). При закрытии окна вызывается ``tab.shutdown()``.
"""
from __future__ import annotations

import os
import sys
import time
import traceback

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

WINDOW_TITLE = "VirtualLive · Замена лиц"
APP_NAME = "VirtualLive"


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
                f"{APP_NAME} — ошибка",
                f"Произошла непредвиденная ошибка:\n\n{exc}\n\n"
                f"Подробности: {log_path}",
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

        # Импорт ПОСЛЕ установки excepthook, чтобы ошибки загрузки тоже логировались.
        from fs_tab import BG, FaceSwapTab

        _set_windows_app_id()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("dark-blue")

        root = ctk.CTk(fg_color=BG)
        root.title(WINDOW_TITLE)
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

        def _close() -> None:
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
            mb.showerror(f"{APP_NAME} — ошибка запуска", text[-1800:])
        except Exception:
            print(text, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
