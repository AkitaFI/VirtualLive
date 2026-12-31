# -*- coding: utf-8 -*-
"""Smoke test: photo -> photo face swap.

Usage:
    .venv\Scripts\python.exe tools\smoke_photo.py [--src samples\src1.jpg] [--dst samples\src2.jpg]

Uses samples/src1.jpg (source face) and samples/src2.jpg (target) from the
local samples/ folder (not shipped in git; put your own test photos there). Verifies:
  * output file exists and differs from target in the face region
  * a face is still detected in the output
  * prints providers and timings
"""
from __future__ import annotations

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np  # noqa: E402
import cv2  # noqa: E402

from engine import (  # noqa: E402
    FaceSwapEngine, OUTPUTS_DIR, SAMPLES_DIR, imread_unicode,
    imwrite_unicode, pick_providers, provider_label, timestamp_name,
)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=os.path.join(SAMPLES_DIR, "src1.jpg"))
    ap.add_argument("--dst", default=os.path.join(SAMPLES_DIR, "src2.jpg"))
    ap.add_argument("--det-size", type=int, default=640)
    ap.add_argument("--which", default="largest")
    a = ap.parse_args()

    print("providers:", provider_label(pick_providers()))
    print("src:", a.src)
    print("dst:", a.dst)
    if not os.path.isfile(a.src) or not os.path.isfile(a.dst):
        print("FAIL: sample images missing")
        return 2

    engine = FaceSwapEngine(det_size=a.det_size, log=print)
    out_path = os.path.join(OUTPUTS_DIR, timestamp_name("smoke_photo", ".jpg"))
    res = engine.swap_image(
        a.src, a.dst, out_path,
        which=a.which, det_size=a.det_size,
        progress_cb=lambda p, m: print(f"  [{p*100:3.0f}%] {m}"),
    )
    print("result:", res.ok, res.message, f"{res.elapsed_s:.2f}s")
    if not res.ok or not os.path.isfile(out_path):
        print("FAIL: swap_image failed")
        return 1

    target = imread_unicode(a.dst)
    out = imread_unicode(out_path)
    if target is None or out is None or target.shape != out.shape:
        print("FAIL: cannot read output or shape mismatch")
        return 1

    diff = np.abs(out.astype(np.int32) - target.astype(np.int32))
    mean_diff = float(diff.mean())
    # Face region: detect on the output (recognizer runs, so we get bbox)
    faces = engine.detect_source_faces(out_path)[1]
    if not faces:
        print("FAIL: no face detected in output")
        return 1
    f = faces[0]
    x1, y1, x2, y2 = f.bbox
    x1 = max(0, x1); y1 = max(0, y1)
    face_diff = float(diff[y1:y2, x1:x2].mean())
    changed = float((diff[y1:y2, x1:x2].max(axis=2) > 12).mean() * 100.0)
    print(f"output: {out_path} ({os.path.getsize(out_path)} bytes)")
    print(f"mean diff overall: {mean_diff:.2f} | face region: {face_diff:.2f} "
          f"| changed pixels in face: {changed:.1f}%")
    print(f"face detected in output: score={f.score:.2f} bbox={f.bbox}")
    ok = mean_diff > 0.2 and face_diff > 5.0 and changed > 20.0
    print("PASS" if ok else "FAIL: face region not changed enough")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
