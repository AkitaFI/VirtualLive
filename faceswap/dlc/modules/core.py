# -*- coding: utf-8 -*-
"""Minimal replacement for upstream ``modules/core.py``.

The true Deep-Live-Cam ``core.py`` is the CLI/GUI entry point: it parses
arguments, imports PySide6 UI, torch and tensorflow and drives either the GUI
or the headless pipeline.  VirtualLive vendors only the *processing* modules
and drives them from its own engine / HTTP service, so the only symbol those
modules actually need from ``core`` is :func:`update_status`.

Local modification (VirtualLive): this shim keeps the upstream call signature
(``update_status(message, scope='DLC.CORE')``) and forwards messages to an
optional listener installed by :mod:`faceswap.dlc_bridge` (or the VirtualLive
logger), instead of calling the Qt status bar.
"""

from __future__ import annotations

from typing import Callable, Optional

LISTENER: Optional[Callable[[str, str], None]] = None


def set_listener(callback: Optional[Callable[[str, str], None]]) -> None:
    """Install a ``callback(message, scope)`` that receives status messages."""
    global LISTENER
    LISTENER = callback


def update_status(message: str, scope: str = "DLC.CORE") -> None:
    """Report a status/progress message (upstream UI helper)."""
    callback = LISTENER
    if callback is not None:
        try:
            callback(str(message), str(scope))
            return
        except Exception:
            pass
    print(f"[{scope}] {message}", flush=True)
