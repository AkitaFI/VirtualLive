# -*- coding: utf-8 -*-
"""Embeddable-tab smoke test: FaceSwapTab inside a withdrawn CTk root.

No models, no camera and no sample photos are required. Verifies the shell
contract from docs/DEV_SPEC.md:

  * ``FaceSwapTab(master)`` is a ``ctk.CTkFrame`` and builds its UI without
    calling window-level methods (title/geometry/minsize/iconbitmap/protocol/
    withdraw) on itself;
  * the tab's own widgets exist (photo/video/webcam modes, DLC-look controls,
    backend switch, status variable);
  * ``shutdown()`` is idempotent and stops the polling timers;
  * a late Colab probe result does not overwrite the badge after switching to
    local mode.

Optionally pass ``--swap --src ... --dst ...`` to also run a real local photo
swap through the tab's worker path (requires models; see VL_FS_MODELS).

Run: .venv\\Scripts\\python.exe tools\\smoke_tab_headless.py
"""
from __future__ import annotations

import argparse
import os
import sys
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import customtkinter as ctk  # noqa: E402

from fs_tab import FaceSwapTab  # noqa: E402


def pump(tab, seconds: float) -> None:
    end = time.time() + seconds
    while time.time() < end:
        try:
            tab.update()
        except Exception:
            break
        time.sleep(0.02)


def wait_until(tab, predicate, timeout: float = 180.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            tab.update()
        except Exception:
            return False
        if predicate():
            return True
        time.sleep(0.05)
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--swap", action="store_true",
                    help="also run a local photo swap through the tab (needs models + photos)")
    ap.add_argument("--src", default="")
    ap.add_argument("--dst", default="")
    args = ap.parse_args()

    root = ctk.CTk()
    root.withdraw()
    title_before = root.title()
    try:
        t0 = time.time()
        tab = FaceSwapTab(root)
        tab.pack(fill="both", expand=True)
        root.update()
        print("created in %.2fs; is CTkFrame=%s" % (time.time() - t0, isinstance(tab, ctk.CTkFrame)))
        assert isinstance(tab, ctk.CTkFrame), "FaceSwapTab must subclass ctk.CTkFrame"
        # No window-level calls may have been made by __init__.
        assert root.title() == title_before, "FaceSwapTab changed the root title: %r" % root.title()
        # The UI is bilingual: English by default, Russian after the language
        # switch.  Accept either set of tab labels (localised at build time).
        assert tab._tabs in (["Фото", "Видео", "Веб-камера"],
                             ["Photo", "Video", "Webcam"]), tab._tabs
        assert hasattr(tab, "shutdown") and callable(tab.shutdown)
        assert tab.where_seg.get() in ("Colab T4", "Локально", "Local"), tab.where_seg.get()
        print("mode:", tab.mode_seg.get(), "| where:", tab.where_seg.get())
        print("look:", tab._look().mask_mode, "| webcam outputs:", tab.webcam_output_seg.cget("values"))

        pump(tab, 0.8)

        # Switch to local mode; a late Colab probe must not overwrite the badge.
        local_label = "Локально" if "Локально" in (tab.where_seg.cget("values") or []) else "Local"
        tab.where_seg.set(local_label)
        tab._on_where_changed(local_label)
        pump(tab, 0.2)
        badge_local = tab.provider_badge.cget("text")
        tab._on_colab_status({"backend": "shared", "available": False, "reason": "late"})
        pump(tab, 0.2)
        assert tab.provider_badge.cget("text") == badge_local, "late probe overwrote the local badge"
        print("local provider badge:", badge_local)

        if args.swap:
            src = args.src or os.path.join(BASE_DIR, "samples", "src1.jpg")
            dst = args.dst or os.path.join(BASE_DIR, "samples", "src2.jpg")
            if not (os.path.isfile(src) and os.path.isfile(dst)):
                print("FAIL: --swap needs --src/--dst (or faceswap/samples/src1.jpg, src2.jpg)")
                return 2
            tab.load_source(src)
            assert wait_until(tab, lambda: len(tab.source_faces) >= 1, 90.0), \
                "source face not detected: %s" % tab.source_status.cget("text")
            tab.select_target_image(dst)
            pump(tab, 0.2)
            tab.start_photo_swap()
            assert wait_until(tab, lambda: (not tab._processing) and tab._last_result is not None, 240.0), \
                "photo swap worker timed out"
            res = tab._last_result
            print("swap: ok=%s msg=%r output=%s" % (res.ok, res.message, res.output_path))
            assert res.ok and os.path.isfile(res.output_path), "local photo swap failed"

        t1 = time.time()
        tab.shutdown()
        dt = time.time() - t1
        assert tab._shutdown_done is True
        assert tab._poll_after_id is None and tab._webcam_after_id is None
        tab.shutdown()  # idempotent
        pump(tab, 0.2)
        print("shutdown() in %.2fs; idempotent OK" % dt)
        print("PASS")
        return 0
    except AssertionError as exc:
        print("FAIL:", exc)
        return 1
    except Exception as exc:  # pragma: no cover
        import traceback
        traceback.print_exc()
        print("FAIL (exception):", exc)
        return 1
    finally:
        try:
            root.destroy()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
