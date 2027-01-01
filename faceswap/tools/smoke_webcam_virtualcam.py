# -*- coding: utf-8 -*-
"""Smoke test: virtual webcam (OBS Virtual Camera) + tracking + async swap.

Runs entirely without a physical webcam: a synthetic "camera" (moving/zooming
face image) feeds the pipeline through a fake capture object; tracking and
async swap run for real on the local GPU; frames are sent to OBS Virtual Camera
and read back through DirectShow to prove they actually reach the device.

Also checks the UI webcam tab wiring (segmented output switch, camera probe) in
a withdrawn window.

Run: .venv\\Scripts\\python.exe tools\\smoke_webcam_virtualcam.py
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

import webcam_live  # noqa: E402
from engine import SAMPLES_DIR, imread_unicode  # noqa: E402
from live_tracker import LiveFaceTracker  # noqa: E402
from webcam_live import (  # noqa: E402
    run_webcam, virtual_camera_available, list_cameras_detailed, physical_cameras,
)


class FakeCamera:
    """Synthetic webcam: crops/pans/zooms a face photo at ~30 fps."""

    def __init__(self, image_path: str, frames: int = 45) -> None:
        img = imread_unicode(image_path)
        if img is None:
            raise RuntimeError(f"cannot read {image_path}")
        self.img = img
        self.h, self.w = img.shape[:2]
        self.frames = frames
        self.i = 0
        self.opened = True

    def isOpened(self) -> bool:
        return self.opened

    def set(self, *a, **k):
        return True

    def release(self) -> None:
        self.opened = False

    def read(self):
        if not self.opened or self.i >= self.frames:
            return False, None
        s = 0.55
        cw, ch = int(self.w * s), int(self.h * s)
        x = int((self.w - cw) / 2 + 90 * np.sin(self.i * 0.06))
        y = int((self.h - ch) / 2 + 40 * np.cos(self.i * 0.05))
        crop = self.img[max(0, y):y + ch, max(0, x):x + cw]
        frame = cv2.resize(crop, (640, 480))
        self.i += 1
        time.sleep(0.033)
        return True, frame


def main() -> int:
    src = os.path.join(SAMPLES_DIR, "src1.jpg")
    face_img = os.path.join(SAMPLES_DIR, "photo_new.jpg")
    if not (os.path.isfile(src) and os.path.isfile(face_img)):
        print("FAIL: samples missing")
        return 2

    ok, info = virtual_camera_available()
    print("OBS Virtual Camera available:", ok, "|", info)
    if not ok:
        print("FAIL: OBS Virtual Camera not available (install/start OBS Studio)")
        return 1
    print("cameras:", [(c["index"], c["name"]) for c in list_cameras_detailed()],
          "| physical:", [c["name"] for c in physical_cameras()])

    import pyvirtualcam
    from engine import FaceSwapEngine

    # 1) tracker unit: textured frames moving 3 px/frame; detector runs rarely.
    # Keypoints sit on the face in the 640x480 texture (where optical flow has
    # real edges to track), not on the flat background.
    tr = LiveFaceTracker(detect_every=5)
    base = np.float32([[240, 190], [300, 190], [270, 225], [250, 255], [290, 255]])

    class _F:
        def __init__(self, x, y):
            self.bbox = np.float32([x - 60, y - 70, x + 60, y + 70])
            self.kps = base + np.float32([x - 270, y - 225])
            self.det_score = 0.9

    tex = imread_unicode(face_img)
    tex = cv2.resize(tex, (640, 480))

    def make_frame(i: int):
        M = np.float32([[1, 0, 3 * i], [0, 1, i]])
        return cv2.warpAffine(tex, M, (640, 480), borderMode=cv2.BORDER_REPLICATE)

    calls = {"n": 0}

    def detect(frame):
        calls["n"] += 1
        i = tr._frame_idx
        return _F(270 + 3 * i, 225 + i)

    tracked_flags = []
    for i in range(30):
        r = tr.update(make_frame(i), detect)
        tracked_flags.append(bool(r and r.tracked))
    print(f"tracker: detections={calls['n']}/30 frames, tracked={sum(tracked_flags)}, stats={tr.stats}")
    if calls["n"] > 8 or sum(tracked_flags) < 15:
        print("FAIL: tracker did not track between detections")
        return 1

    # 2) full pipeline: fake camera -> tracker -> async swap -> OBS Virtual Camera.
    # The OBS Virtual Camera only emits frames while pyvirtualcam is sending, so
    # the readback runs in parallel with the pipeline (a separate reader thread).
    engine = FaceSwapEngine(det_size=320, log=print)
    frames_out: list = []

    orig_open = webcam_live._open_capture
    webcam_live._open_capture = lambda idx: FakeCamera(face_img, frames=45)
    stop = threading.Event()
    result_holder: dict = {}
    readback = {"frames": 0, "means": [], "changing": 0, "error": ""}
    stream_timer = {"armed": False}

    def on_frame(frame, fps):
        frames_out.append(frame.copy())
        # Start the 16 s streaming window on the first produced frame: model
        # loading (5–30 s depending on GPU cache/disk) must not eat the window.
        if not stream_timer["armed"]:
            stream_timer["armed"] = True
            threading.Timer(16.0, stop.set).start()

    def pipe() -> None:
        try:
            result_holder["res"] = run_webcam(
                engine, src, camera_index=0, det_size=320,
                output_mode="obs", show_window=False,
                stop_event=stop, frame_cb=on_frame,
                virtual_fps=30, mirror=False,
            )
        except Exception as exc:  # pragma: no cover
            result_holder["err"] = exc
        finally:
            stop.set()

    def reader() -> None:
        """Read OBS Virtual Camera while the pipeline is sending frames.

        Uses ffmpeg dshow (imageio-ffmpeg binary): OpenCV's DirectShow backend
        cannot open the virtual camera reliably by index on this machine.
        Waits until the pipeline has produced frames (models loaded + virtual
        camera opened), then reads in parallel while it is still sending.
        """
        import subprocess
        import imageio_ffmpeg

        t_wait = time.time() + 50.0
        while time.time() < t_wait and not frames_out and not stop.is_set():
            time.sleep(0.15)
        if not frames_out:
            readback["error"] = "pipeline never produced frames"
            return
        time.sleep(0.3)
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        cmd = [
            ffmpeg, "-hide_banner", "-loglevel", "error",
            "-f", "dshow", "-i", "video=OBS Virtual Camera",
            "-frames:v", "8", "-f", "rawvideo", "-pix_fmt", "bgr24", "-",
        ]
        try:
            proc = subprocess.run(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=20, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            data = proc.stdout
            fsize = 640 * 480 * 3
            n = len(data) // fsize
            frames = np.frombuffer(data[: n * fsize], np.uint8).reshape(n, 480, 640, 3)
            readback["frames"] = n
            readback["means"] = [round(float(f.mean()), 1) for f in frames]
            readback["changing"] = sum(
                1 for i in range(1, n)
                if float(np.abs(frames[i].astype(np.int16) - frames[i - 1].astype(np.int16)).mean()) > 0.3
            )
            if n == 0:
                readback["error"] = (proc.stderr or b"").decode("utf-8", "replace")[-200:]
        except Exception as exc:
            readback["error"] = repr(exc)

    th_pipe = threading.Thread(target=pipe, name="smoke-pipe", daemon=True)
    th_read = threading.Thread(target=reader, name="smoke-reader", daemon=True)
    th_pipe.start()
    time.sleep(1.0)
    th_read.start()
    try:
        th_pipe.join(timeout=90.0)
    finally:
        webcam_live._open_capture = orig_open
        stop.set()
    th_read.join(timeout=25.0)
    res = result_holder.get("res")
    if res is None:
        print("FAIL: pipeline crashed:", result_holder.get("err"))
        return 1
    print(f"pipeline: ok={res.ok} {res.message}")
    print(f"  fps={res.fps:.1f} swaps={res.faces_swapped} meta={res.meta}")
    if not res.ok:
        print("FAIL: webcam pipeline failed:", res.message)
        return 1
    if res.faces_swapped < 1:
        print("FAIL: no swaps performed")
        return 1
    tracker_stats = (res.meta or {}).get("tracker", {})
    if tracker_stats.get("tracked", 0) < 5:
        print("FAIL: tracker did not track during the loop:", tracker_stats)
        return 1

    # 3) verify frames actually reached OBS Virtual Camera (read in parallel above)
    print(f"OBS VC readback: frames={readback['frames']}, means={readback['means'][:6]}, "
          f"changing={readback['changing']}, err={readback['error']}")
    if readback["frames"] < 3:
        print("FAIL: could not read frames from OBS Virtual Camera while sending")
        return 1

    # 4) UI wiring (withdrawn window): output switch + camera list + hint
    import customtkinter as ctk
    from fs_tab import FaceSwapTab
    root = ctk.CTk()
    root.withdraw()
    app = FaceSwapTab(root)
    app.pack(fill="both", expand=True)
    root.update()
    try:
        for _ in range(15):
            app.update(); time.sleep(0.03)
        app.webcam_output_seg.set("Виртуальная камера")
        app._on_webcam_output_changed("Виртуальная камера")
        app.update()
        hint = app.webcam_hint.cget("text")
        print("UI hint (OBS):", hint[:110])
        assert "Виртуальная камера" in hint or "OBS" in hint
        app._on_cameras_found(list_cameras_detailed())
        app.update()
        print("UI camera menu:", app.camera_menu.get())
        app.webcam_output_seg.set("Превью в окне")
        app._on_webcam_output_changed("Превью в окне")
        app.update()
        assert "OBS" in app.webcam_hint.cget("text")
        print("UI webcam tab: OK")
    finally:
        try:
            app.shutdown()
            root.destroy()
        except Exception:
            pass

    print("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
