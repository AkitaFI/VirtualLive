# -*- coding: utf-8 -*-
"""Check the local faceswap installation (models, providers, ffmpeg, GUI libs).

Run: .venv\Scripts\python.exe tools\check_env.py
"""
from __future__ import annotations

import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

from engine import (  # noqa: E402
    BUFFALO_DIR, MODELS_DIR, OUTPUTS_DIR, SAMPLES_DIR, SWAPPER_PATH,
    available_providers, find_ffmpeg, pick_providers, provider_label,
    resolve_buffalo_dir,
)

EXPECTED = {
    "buffalo_l.zip": 288621354,
    "inswapper_128.onnx": 554253681,
}


def main() -> int:
    ok = True
    print("Python:", sys.version.split()[0], "|", sys.executable)
    print("Providers available:", available_providers())
    print("Providers selected :", provider_label(pick_providers()))
    chosen = [str(p[0] if isinstance(p, (tuple, list)) else p) for p in pick_providers()]
    if not any(("DmlExecutionProvider" in p or "CUDAExecutionProvider" in p
                or "CoreMLExecutionProvider" in p) for p in chosen):
        print("WARN: ускорение недоступно, будет CPU (медленно)")
    try:
        import insightface, cv2, numpy, PIL, customtkinter
        print("insightface:", insightface.__version__, "| cv2:", cv2.__version__,
              "| numpy:", numpy.__version__, "| Pillow:", PIL.__version__,
              "| customtkinter:", customtkinter.__version__)
    except Exception as exc:
        print("FAIL: import error:", exc)
        ok = False
    try:
        import onnxruntime as ort
        print("onnxruntime:", ort.__version__)
    except Exception as exc:
        print("FAIL: onnxruntime:", exc)
        ok = False
    ff = find_ffmpeg()
    print("ffmpeg:", ff or "NOT FOUND (video will be mp4v without audio)")
    if not ff:
        ok = False
    bdir = resolve_buffalo_dir(MODELS_DIR)
    missing = [n for n in ("det_10g.onnx", "w600k_r50.onnx")
               if not (bdir and os.path.isfile(os.path.join(bdir, n)))]
    print("models dir:", MODELS_DIR)
    print("buffalo_l dir:", bdir or BUFFALO_DIR, "| missing:", missing or "none")
    print("inswapper:", SWAPPER_PATH, os.path.getsize(SWAPPER_PATH) if os.path.isfile(SWAPPER_PATH) else "MISSING")
    if missing or not os.path.isfile(SWAPPER_PATH):
        ok = False
    print("outputs dir:", OUTPUTS_DIR, "| samples dir:", SAMPLES_DIR)
    print("RESULT:", "OK" if ok else "PROBLEMS FOUND")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
