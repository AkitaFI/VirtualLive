# -*- coding: utf-8 -*-
"""AI Face Swap — точка входа.

Запуск:
    .venv\Scripts\pythonw.exe run_faceswap.py     (без консоли, так делает FaceSwap.bat)
    .venv\Scripts\python.exe  run_faceswap.py     (с консолью, удобно для отладки)
"""
from __future__ import annotations

import os
import sys
import traceback

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)


def _install_excepthook() -> None:
    """Write unhandled errors to logs/ and show them in a message box."""
    log_path = os.path.join(BASE_DIR, "logs", "error.log")

    def hook(exc_type, exc, tb):
        text = "".join(traceback.format_exception(exc_type, exc, tb))
        try:
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(f"\n===== {__import__('time').strftime('%Y-%m-%d %H:%M:%S')} =====\n")
                fh.write(text)
        except Exception:
            pass
        try:
            import tkinter.messagebox as mb
            mb.showerror(
                "AI Face Swap — ошибка",
                f"Произошла непредвиденная ошибка:\n\n{exc}\n\n"
                f"Подробности: {log_path}",
            )
        except Exception:
            print(text, file=sys.stderr)

    sys.excepthook = hook


def main() -> int:
    _install_excepthook()
    try:
        # Импорт ПОСЛЕ установки excepthook, чтобы ошибки загрузки тоже логировались.
        from ui import FaceSwapApp
        app = FaceSwapApp()
        app.mainloop()
        return 0
    except Exception:
        _install_excepthook()
        import traceback as _tb
        text = _tb.format_exc()
        try:
            os.makedirs(os.path.join(BASE_DIR, "logs"), exist_ok=True)
            with open(os.path.join(BASE_DIR, "logs", "error.log"), "a", encoding="utf-8") as fh:
                fh.write("\n===== startup failure =====\n" + text)
        except Exception:
            pass
        try:
            import tkinter.messagebox as mb
            mb.showerror("AI Face Swap — ошибка запуска", text[-1800:])
        except Exception:
            print(text, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
