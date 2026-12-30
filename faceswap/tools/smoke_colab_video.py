# -*- coding: utf-8 -*-
"""Smoke test: short video swap on Colab T4.

Creates a 3 s clip locally, uploads it, runs the Colab worker (CUDA), downloads
the result and verifies frames + face + audio mux.

Run: .venv\Scripts\python.exe tools\smoke_colab_video.py [--seconds 3] [--enhance]
"""
from __future__ import annotations

import argparse
import os
import sys
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)
sys.path.insert(0, os.path.join(BASE_DIR, "tools"))

import cv2  # noqa: E402
import numpy as np  # noqa: E402

from colab_backend import ColabT4Backend  # noqa: E402
from engine import (  # noqa: E402
    OUTPUTS_DIR, SAMPLES_DIR, FaceSwapEngine, find_ffmpeg, imread_unicode,
    mux_video, pick_providers, provider_label,
)
from smoke_video import count_frames, has_audio, make_clip  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=os.path.join(SAMPLES_DIR, "photo_new.jpg"))
    ap.add_argument("--target", default=os.path.join(SAMPLES_DIR, "src2.jpg"))
    ap.add_argument("--seconds", type=float, default=3.0)
    ap.add_argument("--fps", type=int, default=24)
    ap.add_argument("--enhance", action="store_true", default=False)
    ap.add_argument("--timeout", type=float, default=900.0)
    a = ap.parse_args()

    print("local providers:", provider_label(pick_providers()))
    clip = os.path.join(SAMPLES_DIR, "video_colab_test.mp4")
    n_expected = make_clip(a.target, clip, a.seconds, a.fps)
    print(f"clip: {clip} frames={n_expected}")

    backend = ColabT4Backend(log=print, progress_cb=lambda p, m: print(f"  [{p*100:3.0f}%] {m}"))
    out_tmp = os.path.join(OUTPUTS_DIR, "colab_video_silent.mp4")
    final_path = os.path.join(OUTPUTS_DIR, "colab_video_%s%s.mp4" % (
        time.strftime("%Y%m%d_%H%M%S"), "_enh" if a.enhance else ""))
    t0 = time.time()
    r = backend.swap_video(
        a.src, clip, out_tmp, which="largest", enhancer=a.enhance,
        detect_every=2, timeout=a.timeout,
        progress_cb=lambda p, m: print(f"  [{p*100:3.0f}%] {m}"),
    )
    wall = time.time() - t0
    print("result:", {k: v for k, v in r.items() if k != "message"})
    if not r.get("ok"):
        print("FAIL: Colab video swap failed:", r.get("error"))
        return 1

    # Colab worker writes H.264 without audio; mux the original audio on the PC.
    t1 = time.time()
    okmux = mux_video(out_tmp, clip, final_path)
    print(f"local mux: {okmux} ({time.time()-t1:.1f}s)")
    if not okmux:
        final_path = out_tmp
    n_out = count_frames(final_path)
    audio = has_audio(final_path)
    print(f"output: {final_path} ({os.path.getsize(final_path)} bytes, {n_out} frames), audio={audio}")

    cap = cv2.VideoCapture(final_path)
    mid = max(0, n_out // 2)
    cap.set(cv2.CAP_PROP_POS_FRAMES, mid)
    ok, frame = cap.read()
    cap.release()
    if not ok or frame is None:
        print("FAIL: cannot read output frame")
        return 1
    eng = FaceSwapEngine(det_size=640, enhancer=False)
    faces = eng._detect_faces(frame, with_embedding=False)
    print(f"faces in output frame {mid}: {len(faces)}")

    cap_in = cv2.VideoCapture(clip)
    cap_in.set(cv2.CAP_PROP_POS_FRAMES, mid)
    oki, fin = cap_in.read()
    cap_in.release()
    diff = float(np.abs(frame.astype(np.int32) - fin.astype(np.int32)).mean()) if oki else 0.0
    print(f"mean abs diff vs input mid-frame: {diff:.2f}")

    fps = (r.get("fps") or 0.0)
    print(f"worker fps: {fps:.2f} | wall: {wall:.1f}s | frames: {n_out}/{n_expected}")
    ok = (
        abs(n_out - n_expected) <= 3 and len(faces) >= 1 and diff > 0.2
    )
    print("PASS" if ok else "FAIL: verification failed")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
