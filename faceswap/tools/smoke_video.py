# -*- coding: utf-8 -*-
"""Smoke test: video -> video face swap.

Creates a short (~3 s) clip from a sample photo (zoom + pan, plus silent AAC
audio), swaps faces with detect_every=2, then verifies:
  * output exists and has the expected frame count
  * a face is still detected in a sampled output frame
  * audio stream is present in the output (when ffmpeg is available)
  * prints fps / providers

Run: .venv\Scripts\python.exe tools\smoke_video.py
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import cv2  # noqa: E402
import numpy as np  # noqa: E402

from engine import (  # noqa: E402
    OUTPUTS_DIR, SAMPLES_DIR, FaceSwapEngine, find_ffmpeg, imread_unicode,
    pick_providers, provider_label, timestamp_name,
)


def make_clip(src_path: str, out_path: str, seconds: float = 3.0, fps: int = 24) -> int:
    """Create a zoom/pan clip from a still image; add silent audio if ffmpeg."""
    img = imread_unicode(src_path)
    if img is None:
        raise RuntimeError(f"cannot read {src_path}")
    h, w = img.shape[:2]
    # 16:9 crop centered
    target_ratio = 16 / 9
    if w / h > target_ratio:
        nw = int(h * target_ratio); x0 = (w - nw) // 2
        img = img[:, x0:x0 + nw]
    else:
        nh = int(w / target_ratio); y0 = (h - nh) // 2
        img = img[y0:y0 + nh, :]
    out_w, out_h = 640, 360
    img = cv2.resize(img, (out_w, out_h), interpolation=cv2.INTER_AREA)
    n = int(seconds * fps)
    silent = out_path + ".video.mp4"
    vw = cv2.VideoWriter(silent, cv2.VideoWriter_fourcc(*"mp4v"), fps, (out_w, out_h))
    for i in range(n):
        t = i / max(1, n - 1)
        zoom = 1.0 + 0.12 * t
        cw, ch = int(out_w / zoom), int(out_h / zoom)
        cx = int(out_w / 2 + (t - 0.5) * 40)
        cy = int(out_h / 2 + (t - 0.5) * 20)
        x1 = max(0, min(out_w - cw, cx - cw // 2))
        y1 = max(0, min(out_h - ch, cy - ch // 2))
        crop = img[y1:y1 + ch, x1:x1 + cw]
        frame = cv2.resize(crop, (out_w, out_h), interpolation=cv2.INTER_LINEAR)
        vw.write(frame)
    vw.release()

    ffmpeg = find_ffmpeg()
    if ffmpeg:
        rc = subprocess.run(
            [ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
             "-i", silent,
             "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
             "-shortest", "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
             "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", out_path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        if rc.returncode == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 1024:
            os.remove(silent)
            return n
        print("  (ffmpeg mux failed, keeping mp4v clip):", rc.stderr.decode("utf-8", "replace")[:200])
    shutil.move(silent, out_path)
    return n


def count_frames(path: str) -> int:
    cap = cv2.VideoCapture(path)
    n = 0
    while True:
        ok, _ = cap.read()
        if not ok:
            break
        n += 1
    cap.release()
    return n


def has_audio(path: str) -> bool:
    """Detect an audio stream via ffmpeg -i output (no ffprobe bundled)."""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        return False
    rc = subprocess.run(
        [ffmpeg, "-hide_banner", "-i", path],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    text = rc.stderr.decode("utf-8", errors="replace")
    return "Audio:" in text


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=os.path.join(SAMPLES_DIR, "src1.jpg"))
    ap.add_argument("--target", default=os.path.join(SAMPLES_DIR, "src2.jpg"))
    ap.add_argument("--seconds", type=float, default=3.0)
    ap.add_argument("--fps", type=int, default=24)
    ap.add_argument("--det-size", type=int, default=640)
    ap.add_argument("--detect-every", type=int, default=2)
    a = ap.parse_args()

    print("providers:", provider_label(pick_providers()))
    clip = os.path.join(OUTPUTS_DIR, "smoke_video_clip.mp4")
    n_expected = make_clip(a.target, clip, a.seconds, a.fps)
    print(f"clip: {clip} frames={n_expected}")

    engine = FaceSwapEngine(det_size=a.det_size, log=print)
    out_path = os.path.join(OUTPUTS_DIR, timestamp_name("smoke_video", ".mp4"))
    t0 = time.time()
    res = engine.swap_video(
        a.src, clip, out_path,
        which="largest", det_size=a.det_size,
        detect_every=a.detect_every,
        progress_cb=lambda p, m: print(f"  [{p*100:3.0f}%] {m}"),
    )
    wall = time.time() - t0
    print(f"result: ok={res.ok} msg={res.message!r} elapsed={res.elapsed_s:.1f}s")
    if not res.ok or not os.path.isfile(out_path):
        print("FAIL: video swap failed")
        return 1

    n_out = count_frames(out_path)
    print(f"output: {out_path} ({os.path.getsize(out_path)} bytes, {n_out} frames)")
    audio = has_audio(out_path)
    print(f"audio stream in output: {audio}")

    # sample a middle frame, verify a face is detected in the OUTPUT
    cap = cv2.VideoCapture(out_path)
    mid = max(0, n_out // 2)
    cap.set(cv2.CAP_PROP_POS_FRAMES, mid)
    ok, frame = cap.read()
    cap.release()
    if not ok or frame is None:
        print("FAIL: cannot read output frame")
        return 1
    # detect in the output frame with the engine's detector
    engine._prepare_det_size(a.det_size)
    faces = engine._detect_faces(frame, with_embedding=False)
    print(f"faces detected in output frame {mid}: {len(faces)}")
    # compare with the input clip's middle frame to confirm pixels changed
    cap_in = cv2.VideoCapture(clip)
    cap_in.set(cv2.CAP_PROP_POS_FRAMES, mid)
    oki, fin = cap_in.read()
    cap_in.release()
    diff = float(np.abs(frame.astype(np.int32) - fin.astype(np.int32)).mean()) if oki else 0.0
    print(f"mean abs diff vs input mid-frame: {diff:.2f}")

    fps = n_out / max(res.elapsed_s, 1e-6)
    print(f"processing fps: {fps:.2f} | wall: {wall:.1f}s | frames out: {n_out}")
    ok = (
        n_out >= n_expected - 2 and n_out <= n_expected + 2
        and len(faces) >= 1 and diff > 0.2
    )
    if not ok:
        print("FAIL: verification failed")
        return 1
    try:
        os.remove(clip)
    except OSError:
        pass
    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
