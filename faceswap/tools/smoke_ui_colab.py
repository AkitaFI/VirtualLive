# -*- coding: utf-8 -*-
"""Smoke test: UI with Colab T4 backend (photo), headless/withdrawn window.

Verifies that selecting «Colab T4» in the UI actually routes the job through
ColabT4Backend, the status/preview/result are updated, and the output file is
written. Needs a working Colab account (voice/colab_runtime stack).

Samples are not shipped in git: pass --src/--dst or put test photos into
faceswap/samples/ (photo_new.jpg, src2.jpg).

Run: .venv\\Scripts\\python.exe tools\\smoke_ui_colab.py [--src ...] [--dst ...]
"""
from __future__ import annotations

import argparse
import os
import sys
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

from engine import OUTPUTS_DIR, SAMPLES_DIR  # noqa: E402
from fs_tab import FaceSwapTab  # noqa: E402


import customtkinter as ctk  # noqa: E402


def _make_tab():
    """Create a withdrawn CTk root with the embeddable FaceSwapTab inside."""
    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("dark-blue")
    root = ctk.CTk()
    root.withdraw()
    tab = FaceSwapTab(root)
    tab.pack(fill="both", expand=True)
    root.update()
    tab._test_root = root
    return tab


def pump(app, seconds: float) -> None:
    end = time.time() + seconds
    while time.time() < end:
        try:
            app.update()
        except Exception:
            break
        time.sleep(0.02)


def wait_until(app, predicate, timeout: float = 480.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            app.update()
        except Exception:
            return False
        if predicate():
            return True
        time.sleep(0.05)
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=os.path.join(SAMPLES_DIR, "photo_new.jpg"))
    ap.add_argument("--dst", default=os.path.join(SAMPLES_DIR, "src2.jpg"))
    a = ap.parse_args()
    src, dst = a.src, a.dst
    if not os.path.isfile(src) or not os.path.isfile(dst):
        print("FAIL: sample images missing")
        return 2

    app = _make_tab()
    try:
        pump(app, 0.4)
        print("title:", app._test_root.title())
        print("default where:", app.where_seg.get())
        assert app.where_seg.get() == "Colab T4", "Colab T4 must be the default"

        app.load_source(src)
        ok_src = wait_until(app, lambda: len(app.source_faces) >= 1, timeout=90.0)
        assert ok_src, f"source face not detected: {app.source_status.cget('text')}"
        print("source faces:", len(app.source_faces))

        app.select_target_image(dst)
        pump(app, 0.2)
        assert app.target_image_path == dst

        # Colab + no enhancer for speed
        app.enh_switch.deselect()
        assert app._use_colab(), "UI should be in Colab mode"

        before = set(os.listdir(OUTPUTS_DIR))
        t0 = time.time()
        app.start_photo_swap()
        assert app._processing, "worker did not start"
        ok = wait_until(
            app,
            lambda: (not app._processing) and app._last_result is not None,
            timeout=480.0,
        )
        dt = time.time() - t0
        pump(app, 0.2)
        res = app._last_result
        assert ok and res is not None, "worker timed out"
        print(f"worker finished in {dt:.1f}s: ok={res.ok} msg={res.message!r} providers={res.providers}")
        assert res.ok, f"Colab swap failed: {res.message}"
        assert res.meta.get("backend") == "colab", f"expected colab backend, got {res.meta}"
        assert os.path.isfile(res.output_path), "output missing"
        new_files = set(os.listdir(OUTPUTS_DIR)) - before
        assert new_files, "no new output"
        print("new outputs:", sorted(new_files))
        print("status:", app._status_var.get())
        print("progress:", round(float(app.progress.get()), 2))
        assert "Colab T4" in app._status_var.get() or "Готово" in app._status_var.get()
        print("PASS")
        return 0
    except AssertionError as exc:
        print("FAIL:", exc)
        return 1
    except Exception as exc:
        import traceback
        traceback.print_exc()
        print("FAIL (exception):", exc)
        return 1
    finally:
        try:
            app.shutdown()
            app._test_root.destroy()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
