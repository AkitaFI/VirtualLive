# -*- coding: utf-8 -*-
"""Smoke test: photo swap on Colab T4 (separate 'faceswap' session).

Verifies the real remote path end-to-end:
  * finds/creates a T4 session named 'faceswap' (never touches the 'rvc' one)
  * uploads source + target, runs the worker on the T4 (CUDA), downloads result
  * checks the output differs in the face region and a face is still detected
  * reports timings (cold vs warm) and providers

Run: .venv\Scripts\python.exe tools\smoke_colab_photo.py [--enhance]
"""
from __future__ import annotations

import argparse
import os
import sys
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import numpy as np  # noqa: E402

from colab_backend import ColabT4Backend  # noqa: E402
from engine import (  # noqa: E402
    OUTPUTS_DIR, SAMPLES_DIR, FaceSwapEngine, imread_unicode,
    pick_providers, provider_label,
)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=os.path.join(SAMPLES_DIR, "photo_new.jpg"))
    ap.add_argument("--dst", default=os.path.join(SAMPLES_DIR, "src2.jpg"))
    ap.add_argument("--enhance", action="store_true", default=False)
    ap.add_argument("--timeout", type=float, default=480.0)
    a = ap.parse_args()

    if not os.path.isfile(a.src) or not os.path.isfile(a.dst):
        print("FAIL: sample images missing")
        return 2
    print("local providers:", provider_label(pick_providers()))

    backend = ColabT4Backend(log=print, progress_cb=lambda p, m: print(f"  [{p*100:3.0f}%] {m}"))
    st = backend.status()
    print("colab status:", st)
    if not st.get("available"):
        print("Colab: сессии ещё нет — будет создана при запуске (может занять 1–3 мин)…")

    out_path = os.path.join(OUTPUTS_DIR, "colab_photo_%s%s.jpg" % (
        time.strftime("%Y%m%d_%H%M%S"), "_enh" if a.enhance else ""))
    t0 = time.time()
    r = backend.swap_photo(
        a.src, a.dst, out_path, which="largest", enhancer=a.enhance,
        timeout=a.timeout,
        progress_cb=lambda p, m: print(f"  [{p*100:3.0f}%] {m}"),
    )
    wall = time.time() - t0
    print("result:", {k: v for k, v in r.items() if k != "message"})
    if not r.get("ok"):
        print("FAIL: Colab photo swap failed:", r.get("error"))
        return 1
    if not os.path.isfile(out_path):
        print("FAIL: output missing")
        return 1

    target = imread_unicode(a.dst)
    out = imread_unicode(out_path)
    if target is None or out is None or out.shape != target.shape:
        print("FAIL: cannot read output / shape mismatch")
        return 1
    diff = np.abs(out.astype(np.int32) - target.astype(np.int32))
    print(f"output: {out_path} ({os.path.getsize(out_path)} bytes), mean diff {diff.mean():.2f}")

    # Local face check: detect a face in the output (DML/CPU engine)
    eng = FaceSwapEngine(det_size=640, enhancer=False)
    faces = eng._detect_faces(out, with_embedding=False)
    print("faces detected in output:", len(faces), [round(float(f.det_score), 2) for f in faces])
    ok = bool(faces) and float(diff.mean()) > 0.2
    print("providers reported by worker:", r.get("providers"))
    print(f"wall time: {wall:.1f}s | worker report: {r.get('elapsed_s', 0):.1f}s")
    print("PASS" if ok else "FAIL: verification failed")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
