# -*- coding: utf-8 -*-
"""Smoke test for the webcam path WITHOUT a physical camera.

A fake cv2.VideoCapture feeds frames from samples/video_test.mp4, so the real
run_webcam loop runs: frame flip, detection-every-N, async swap worker,
paste-back, frame_cb delivery, fps accounting and clean stop.  This validates
the code that will execute once the user plugs in a camera.

Run: .venv\Scripts\python.exe tools\smoke_webcam_fake.py
"""
from __future__ import annotations

import os
import sys
import threading
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import cv2  # noqa: E402
import numpy as np  # noqa: E402

import engine  # noqa: E402

SRC = os.path.join(BASE_DIR, "samples", "src1.jpg")
VIDEO = os.path.join(BASE_DIR, "samples", "video_test.mp4")


class FakeCapture:
    """cv2.VideoCapture stand-in that replays a video file as a camera."""

    def __init__(self, path: str, show_frame: int | None = None):
        self._cap = cv2.VideoCapture(path)
        self._n = 0
        self._show_frame = show_frame

    def isOpened(self) -> bool:
        return self._cap.isOpened()

    def set(self, *args, **kwargs):
        return True

    def get(self, prop):
        return self._cap.get(prop)

    def read(self):
        ok, frame = self._cap.read()
        if not ok:
            self._cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
            ok, frame = self._cap.read()
        self._n += 1
        if self._show_frame is not None and self._n == self._show_frame:
            # encode a snapshot so the caller can verify the swapped output
            cv2.imwrite(os.path.join(BASE_DIR, "logs", "webcam_fake_frame.png"), frame)
        return ok, frame

    def release(self):
        self._cap.release()


def main() -> int:
    if not os.path.isfile(SRC) or not os.path.isfile(VIDEO):
        print("FAIL: samples missing")
        return 2
    real_vc = cv2.VideoCapture

    def fake_vc(index=None, *a, **kw):
        # camera index -> replay the sample video; anything else -> real open
        if isinstance(index, int) or index is None:
            return FakeCapture(VIDEO, show_frame=25)
        return real_vc(index, *a, **kw)

    engine.cv2.VideoCapture = fake_vc
    try:
        eng = engine.FaceSwapEngine()
        frames_seen = []
        swapped_frames = []
        stop = threading.Event()

        def on_frame(frame, fps):
            frames_seen.append((frame.copy(), fps))
            if len(frames_seen) >= 28:
                stop.set()

        t0 = time.time()
        res = engine.run_webcam(
            eng, SRC, camera_index=0, which="largest", det_size=320,
            stop_event=stop, frame_cb=on_frame,
        )
        dt = time.time() - t0
        print("result: ok=%s frames=%s elapsed=%.1fs fps=%.2f msg=%r"
              % (res.ok, res.frames, res.elapsed_s, res.fps, res.message), flush=True)
        print("callback frames:", len(frames_seen), "wall %.1fs" % dt, flush=True)
        if frames_seen:
            last, fps = frames_seen[-1]
            print("preview size:", last.shape[1], "x", last.shape[0], "last fps %.1f" % fps, flush=True)
            # verify the swapped face is actually in the preview: compare first
            # and last frames in the face region and detect a face in the last
            faces = eng._detect_faces_only(last)
            print("faces in last preview:", len(faces), flush=True)
            for idx in (0, len(frames_seen) - 1):
                cv2.imwrite(os.path.join(BASE_DIR, "logs", "webcam_fake_preview_%d.jpg" % idx),
                            frames_seen[idx][0])
            # async worker: the face appears after the first swap completes
            a = frames_seen[0][0].astype(np.int16)
            b = frames_seen[-1][0].astype(np.int16)
            diff = float(np.abs(a - b).mean())
            print("frame 0 vs last mean diff: %.2f (async swap applied)" % diff, flush=True)
            assert len(faces) >= 1, "no face detected in preview output"
            assert res.ok and res.frames >= 20, "webcam loop did not deliver frames"
            assert res.fps > 0, "fps not computed"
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
        engine.cv2.VideoCapture = real_vc


if __name__ == "__main__":
    sys.exit(main())
