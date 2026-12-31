#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""VirtualLive — запуск приложения (голос + замена лиц + установка).

    python app.py                  # обычный запуск (вкладка «Голос»)
    python app.py --tab install    # сразу открыть «Установку»
    python app.py --local          # голос считать на локальной GPU
    python app.py --cloud          # голос считать только на Colab T4
    python app.py --autostart      # сразу запустить голос
"""
from __future__ import annotations

import os
import sys


def _bootstrap() -> None:
    root = os.path.dirname(os.path.abspath(__file__))
    if root not in sys.path:
        sys.path.insert(0, root)
    # Keep the CWD stable for relative paths in helper scripts.
    try:
        os.chdir(root)
    except OSError:
        pass


def _fatal(title: str, text: str) -> int:
    try:
        import tkinter.messagebox as mb
        mb.showerror(title, text)
    except Exception:  # noqa: BLE001
        pass
    try:
        sys.stderr.write(text + "\n")
    except Exception:  # noqa: BLE001
        pass
    return 1


def main() -> int:
    _bootstrap()
    try:
        from vl.shell import main as shell_main
    except Exception as exc:  # noqa: BLE001
        import traceback
        return _fatal("VirtualLive — ошибка запуска",
                      "Не удалось загрузить приложение:\n\n%s" % traceback.format_exc())
    try:
        return int(shell_main() or 0)
    except SystemExit as exc:
        return int(exc.code or 0)
    except Exception:  # noqa: BLE001
        import traceback
        text = traceback.format_exc()
        try:
            import vl.paths as paths
            os.makedirs(paths.LOGS_DIR, exist_ok=True)
            with open(os.path.join(paths.LOGS_DIR, "error.log"), "a", encoding="utf-8") as f:
                f.write("\n===== startup failure =====\n" + text)
        except Exception:  # noqa: BLE001
            pass
        return _fatal("VirtualLive — ошибка", text[-2000:])


if __name__ == "__main__":
    sys.exit(main())
