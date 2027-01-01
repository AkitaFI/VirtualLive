# -*- coding: utf-8 -*-
"""Live webcam pipeline: tracking + async swap + preview / OBS Virtual Camera.

Design (own implementation; inspired by Deep-Live-Cam's ideas — AGPL — but no
DLC code is copied):

  camera ──► mirror ──► LiveFaceTracker (SCRFD every N frames, LK optical flow
                          between them, smoothed re-detection)
                 │
                 ├─► worker thread: inswapper on the newest face crop only
                 │     (the frame keeps moving; result is pasted with the
                 │      *current* frame alignment, so preview stays smooth)
                 └─► output: OpenCV window, OBS Virtual Camera, and/or callback
                     (the UI embeds the frames in its "Веб-камера" tab).

The swap model on a 4 GB GPU needs ~0.35–0.45 s per face (≈2–3 updates/s);
the tracker and async paste keep the preview at 20–30 fps while the face
content refreshes at the model's speed.
"""
from __future__ import annotations

# Lazy localisation hook (English default UI; Russian on switch).
try:  # pragma: no cover
    import os as _os
    import sys as _sys
    _ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
    if _ROOT not in _sys.path:
        _sys.path.insert(0, _ROOT)
    from vl import i18n as _i18n
except Exception:  # noqa: BLE001
    _i18n = None


def _wtr(ru: str, *args) -> str:
    """Translate a webcam hint/status template for the current UI language."""
    try:
        if _i18n is None:
            return ru % args if args else ru
        return _i18n.trf(ru, *args) if args else _i18n.tr(ru)
    except Exception:  # noqa: BLE001
        try:
            return ru % args if args else ru
        except Exception:  # noqa: BLE001
            return ru


import os
import subprocess
import sys
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

import cv2
import numpy as np

from live_tracker import LiveFaceTracker, TrackedFace

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _platform_name() -> str:
    """'windows' | 'macos' | 'linux' (matches engine.platform_name)."""
    try:
        from engine import platform_name
        return platform_name()
    except Exception:
        if os.name == "nt":
            return "windows"
        return "macos" if __import__("sys").platform == "darwin" else "linux"


class VirtualCameraError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Devices / virtual camera
# ---------------------------------------------------------------------------
def _camera_backend() -> int:
    """Platform camera backend: DirectShow / AVFoundation / V4L2."""
    try:
        from engine import camera_backend
        return int(camera_backend())
    except Exception:
        return 0


# Camera names per OS used to detect a virtual camera device in the device list.
_VIRTUAL_CAM_HINTS = (
    "obs", "virtual", "obs virtual camera", "droidcam", "iriun",
    "snap camera", "manycam", "xsplit", "v4l2loopback",
)


def _is_virtual_camera_name(name: str) -> bool:
    low = (name or "").lower()
    return any(h in low for h in _VIRTUAL_CAM_HINTS)


def _enumerate_named_cameras():
    """Return [(index, name)] using cv2-enumerate-cameras when supported.

    ``cv2_enumerate_cameras`` supports Windows (DirectShow/MSMF), macOS
    (AVFoundation) and Linux (V4L2/GStreamer) in 1.4.0; on any unsupported
    platform or import failure this raises and the caller falls back to plain
    OpenCV index probing.
    """
    if sys.platform == "darwin":
        # cv2-enumerate-cameras 1.4.0 needs pyobjc AVFoundation on macOS; that
        # binding can fail to load (libswiftCoreMedia) on some Macs.  Fall back
        # to plain OpenCV index probing instead of breaking camera listing.
        raise ImportError("macOS named camera enumeration disabled")
    from cv2_enumerate_cameras import enumerate_cameras
    backend = _camera_backend()
    infos = list(enumerate_cameras(backend)) if backend else list(enumerate_cameras())
    out = []
    for info in infos:
        name = str(getattr(info, "name", "") or f"Камера {info.index}")
        out.append((int(info.index), name))
    return out


def list_cameras_detailed(max_index: int = 8) -> List[Dict[str, object]]:
    """List cameras with names where the OS allows it.

    Windows: DirectShow enumeration via cv2-enumerate-cameras (fallback: probe
    indices with CAP_DSHOW). macOS: AVFoundation enumeration; Linux: V4L2
    enumeration. If named enumeration is unavailable, OpenCV index probing with
    the platform backend is used (generic names «Камера N»).
    """
    found: List[Dict[str, object]] = []
    try:
        for index, name in _enumerate_named_cameras():
            found.append({
                "index": int(index),
                "name": name,
                "is_virtual": _is_virtual_camera_name(name),
            })
        if found:
            return found
    except Exception:
        pass
    # Fallback: probe indices without names using the platform backend.
    backend = _camera_backend()
    for i in range(max_index):
        cap = None
        try:
            cap = cv2.VideoCapture(i, backend) if backend else cv2.VideoCapture(i)
            if cap is not None and cap.isOpened():
                ok, fr = cap.read()
                if ok and fr is not None:
                    found.append({"index": i, "name": f"Камера {i}", "is_virtual": False})
        except Exception:
            pass
        finally:
            if cap is not None:
                cap.release()
    return found


def physical_cameras(max_index: int = 8) -> List[Dict[str, object]]:
    """Cameras suitable as *input* (OBS Virtual Camera excluded)."""
    return [c for c in list_cameras_detailed(max_index) if not c["is_virtual"]]


# Virtual-camera backend preference per OS and the expected device name hints.
def _virtual_cam_backends() -> Tuple[str, ...]:
    p = _platform_name()
    if p == "windows":
        return ("obs",)
    if p == "macos":
        # pyvirtualcam 0.15 registers 'obs' on macOS (CoreMedia extension or
        # DAL plugin depending on the macOS release); keep 'coremedia' as a
        # best-effort alias for custom/older builds.
        return ("obs", "coremedia")
    return ("v4l2loopback", "obs")


def _virtual_cam_hint() -> str:
    p = _platform_name()
    if p == "windows":
        return _wtr("Установите/запустите OBS Studio 30+ (драйвер «OBS Virtual Camera») "
                    "или выберите вывод «Превью в окне».")
    if p == "macos":
        return _wtr("Установите/запустите OBS Studio (виртуальная камера OBS) или "
                    "выберите вывод «Превью в окне».")
    return _wtr("Установите OBS Studio (виртуальная камера OBS) или модуль v4l2loopback "
                "(например: sudo modprobe v4l2loopback video_nr=10 card_label=\"OBS Virtual Camera\" "
                "exclusive_caps=1) и выберите «Превью в окне», если камера недоступна.")


def virtual_camera_display_name() -> str:
    """Short platform-appropriate name of the virtual camera output."""
    p = _platform_name()
    if p == "windows":
        return "OBS Virtual Camera"
    if p == "macos":
        return "OBS Virtual Camera"
    return _wtr("виртуальная камера (v4l2loopback / OBS)")


def virtual_camera_receiver_hint() -> str:
    """Hint shown above the webcam tab: which camera to pick in the receiver."""
    p = _platform_name()
    if p == "windows":
        return _wtr("Совет: чтобы OBS / Discord / игры видели заменённое лицо как веб-камеру, "
                    "выберите «Виртуальная камера», а в приложении-получателе укажите камеру "
                    "«OBS Virtual Camera». Нужен установленный OBS Studio (драйвер виртуальной камеры). "
                    "На 4 ГБ GPU лицо обновляется ~2–4 раза/с, превью идёт плавно "
                    "(трекинг LK + асинхронный свап).")
    if p == "macos":
        return _wtr("Совет: чтобы OBS / Discord / игры видели заменённое лицо как веб-камеру, "
                    "выберите «Виртуальная камера» (нужен OBS Studio с виртуальной камерой OBS), "
                    "а в приложении-получателе укажите «OBS Virtual Camera». "
                    "Если виртуальная камера недоступна — используйте «Превью в окне».")
    return _wtr("Совет: для трансляции заменённого лица в Discord/OBS/игры выберите "
                "«Виртуальная камера» (нужен OBS Studio или v4l2loopback; в приложении-получателе "
                "укажите «OBS Virtual Camera» / устройство v4l2loopback). "
                "Если виртуальная камера недоступна — используйте «Превью в окне».")


def _open_virtual_cam(width: int, height: int, fps: float, backend: Optional[str] = None):
    """Open pyvirtualcam trying the platform backends in order.

    Returns (cam, backend_name). Raises RuntimeError with the collected errors.
    """
    import pyvirtualcam

    backends = (backend,) if backend else _virtual_cam_backends()
    errors = []
    for name in backends:
        try:
            cam = pyvirtualcam.Camera(
                width=int(width), height=int(height), fps=float(fps),
                fmt=pyvirtualcam.PixelFormat.BGR, backend=name, print_fps=False,
            )
            return cam, name
        except Exception as exc:  # try the next backend
            errors.append(f"'{name}': {exc}")
    raise RuntimeError("; ".join(errors))


def virtual_camera_available() -> Tuple[bool, str]:
    """Check that pyvirtualcam + a virtual camera device are usable."""
    try:
        import pyvirtualcam  # noqa: F401
    except Exception as exc:
        return False, _wtr("pyvirtualcam не установлен: %s", exc)
    try:
        cam, backend = _open_virtual_cam(64, 64, 10)
        dev = cam.device
        cam.close()
        return True, f"{dev} ({backend})"
    except Exception as exc:
        return False, (
            _wtr("Виртуальная камера недоступна: %s. %s", exc, _virtual_cam_hint())
        )


class VirtualCameraOutput:
    """Wraps pyvirtualcam with the platform virtual camera backend (RGB, 16:9/4:3)."""

    def __init__(self, width: int = 640, height: int = 480, fps: float = 30.0,
                 backend: Optional[str] = None) -> None:
        try:
            import pyvirtualcam  # noqa: F401
        except Exception as exc:
            raise VirtualCameraError(_wtr("pyvirtualcam не установлен: %s", exc)) from exc
        try:
            self.cam, self.backend = _open_virtual_cam(width, height, fps, backend)
        except Exception as exc:
            raise VirtualCameraError(
                _wtr("Виртуальная камера недоступна. %s Техническая причина: %s",
                     _virtual_cam_hint(), exc)
            ) from exc
        self.device = getattr(self.cam, "device", "OBS Virtual Camera")
        self.width = int(width)
        self.height = int(height)
        self.fps = float(fps)
        self.frames = 0

    def send(self, bgr_frame: np.ndarray) -> None:
        h, w = bgr_frame.shape[:2]
        if (w, h) != (self.width, self.height):
            bgr_frame = cv2.resize(bgr_frame, (self.width, self.height), interpolation=cv2.INTER_LINEAR)
        self.cam.send(np.ascontiguousarray(bgr_frame))
        self.frames += 1

    def close(self) -> None:
        try:
            self.cam.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Output modes
# ---------------------------------------------------------------------------
# "preview" — cv2 window (or UI callback) only
# "obs"     — OBS Virtual Camera (+ optional preview window/callback)
def _open_capture(camera_index: int):
    backend = _camera_backend()
    cap = cv2.VideoCapture(camera_index, backend) if backend else cv2.VideoCapture(camera_index)
    if cap is None or not cap.isOpened():
        cap = cv2.VideoCapture(camera_index)
    if cap is None or not cap.isOpened():
        raise RuntimeError(
            f"Камера {camera_index} не найдена или занята другим приложением. "
            "Подключите физическую камеру и нажмите «Найти камеры»."
        )
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
    cap.set(cv2.CAP_PROP_FPS, 30)
    try:
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    except Exception:
        pass
    return cap


def _paste_result(frame: np.ndarray, bgr_fake: np.ndarray, M: np.ndarray,
                  face, color_match: bool = True) -> np.ndarray:
    """Paste an async swap result onto the *current* frame with the current alignment."""
    try:
        from blending import swap_paste
        return swap_paste(frame, bgr_fake, M, face, mode="feather", color_match=color_match)
    except Exception:
        return frame


def run_webcam(
    engine,
    source_path: str,
    camera_index: int = 0,
    which: str = "largest",
    det_size: int = 320,
    face_index: int = 0,
    output_mode: str = "preview",
    virtual_cam: bool = False,
    show_window: bool = True,
    window_name: str = "VirtualLive · Замена лиц — камера (q / ESC — выход)",
    stop_event: Optional[threading.Event] = None,
    status_cb: Optional[Callable[[str], None]] = None,
    frame_cb: Optional[Callable[[np.ndarray, float], None]] = None,
    mirror: bool = True,
    detect_every: int = 5,
    swap_async: bool = True,
    show_fps: bool = True,
    enhancer: bool = False,
    virtual_fps: float = 30.0,
    tracker: Optional[LiveFaceTracker] = None,
    look=None,
) -> object:
    """Live webcam face swap.

    Parameters
    ----------
    output_mode : "preview" | "obs"
        "obs" sends frames to OBS Virtual Camera (in addition to an optional
        preview window/callback). "preview" shows only the window/callback.
    show_window : draw a cv2 window (set False when the UI embeds frames via
        ``frame_cb``; the UI still enables it if requested).
    frame_cb : called for every processed frame with (bgr_frame, fps).
    look : optional ``dlc_look.LookOptions``.  When given, the DLC-style look
        (soft elliptical mask, forehead/mouth masks, Poisson, opacity,
        sharpness, enhancer, colour match) is used in both the async and sync
        swap paths, and temporal interpolation is applied when
        ``look.interpolation`` is enabled.  ``None`` keeps the original
        behaviour unchanged.
    """
    from engine import SwapResult

    t0 = time.time()
    res = SwapResult(ok=False, providers=engine.provider_names)
    cap = None
    vcam: Optional[VirtualCameraOutput] = None
    stop = stop_event or threading.Event()
    status = status_cb or (lambda msg: None)
    window_created = False
    # --- optional DLC look setup -----------------------------------------
    look_opts = None
    look_landmarks = False
    if look is not None:
        try:
            from dlc_look import LookOptions, look_needs_landmarks
            look_opts = look if isinstance(look, LookOptions) else LookOptions()
            look_landmarks = bool(look_needs_landmarks(look_opts))
        except Exception as exc:
            status(f"DLC-режим недоступен: {exc}")
            look_opts = None

    # Real Deep-Live-Cam live pipeline (default "DLC" mask mode).
    dlc_bridge = None
    dlc_async = None
    dlc_use = False
    if look_opts is not None:
        try:
            import dlc_bridge as _dlc_bridge
            dlc_use = bool(_dlc_bridge.is_dlc_look(look_opts))
        except Exception:
            dlc_use = False
    # A brand-new live session has no previous frame: reset DLC's temporal
    # interpolation cache (run_webcam's DLC post_process handles it after that).
    try:
        import dlc_bridge as _dlc_bridge_reset
        _dlc_bridge_reset.reset_live_state()
    except Exception:
        pass

    try:
        status(_wtr("Подготовка камеры…"))
        engine._prepare_det_size(det_size)
        _, faces = engine.detect_source_faces(source_path)
        if not faces:
            raise RuntimeError(
                "На фото-источнике не найдено лицо. Загрузите другое фото "
                "(анфас, лицо крупнее, хороший свет)."
            )
        source_face = faces[max(0, min(int(face_index), len(faces) - 1))].face
        if dlc_use:
            try:
                dlc_bridge = engine._dlc_bridge()
                dlc_bridge.configure(
                    providers=engine.providers,
                    models_dir=engine._resolve_models_dir(),
                    det_size=det_size, log=engine.log,
                )
                dlc_bridge.share_resources(engine._app, engine._swapper)
                dlc_bridge.reset_live_state()
                if enhancer or look_landmarks:
                    dlc_bridge.ensure_landmarks_model(engine._app)
                if swap_async:
                    engine.swapper  # make sure the model is loaded first
                    dlc_async = dlc_bridge.create_async_swapper()
            except Exception as exc:
                status(_wtr("DLC live: недоступен (%s); legacy-режим", exc))
                dlc_use = False
                dlc_bridge = None
                dlc_async = None
        if enhancer:
            try:
                engine.use_enhancer = True
                if not dlc_use:
                    engine._enhance(np.zeros((8, 8, 3), np.uint8), [])
            except Exception:
                pass

        use_obs = output_mode == "obs" or virtual_cam
        if use_obs:
            status(_wtr("Открытие виртуальной камеры…"))
            vcam = VirtualCameraOutput(width=640, height=480, fps=virtual_fps)

        cap = _open_capture(camera_index)
        if show_window:
            try:
                cv2.namedWindow(window_name, cv2.WINDOW_NORMAL)
                cv2.resizeWindow(window_name, 800, 600)
                window_created = True
            except Exception:
                window_created = False

        tracker = tracker or LiveFaceTracker(detect_every=detect_every)
        tracker.reset()

        def detect_one(frame_bgr):
            if dlc_use and dlc_bridge is not None:
                try:
                    faces = dlc_bridge.detect_live(
                        frame_bgr, which=which, landmarks=bool(look_landmarks)
                    )
                    return faces[0] if faces else None
                except Exception:
                    pass
            dets = engine._pick_faces(engine._detect_faces_only(frame_bgr), which)
            return dets[0] if dets else None

        # --- async swap worker (latest frame only) ---
        lock = threading.Lock()
        state = {
            "job": None, "result": None, "generation": 0,
            "swaps": 0, "swap_ms": 0.0,
        }
        worker_stop = threading.Event()
        color_match = bool(getattr(engine, "color_match", True))

        def worker() -> None:
            while not worker_stop.is_set():
                with lock:
                    job = state["job"]
                    state["job"] = None
                if job is None:
                    time.sleep(0.004)
                    continue
                frame, face = job
                ts = time.perf_counter()
                try:
                    # Serialize with detection/landmarks: DirectML sessions
                    # crash the process when two threads infer at once.
                    with engine._dml_lock:
                        bgr_fake, M = engine.swapper.get(
                            frame, face, source_face, paste_back=False
                        )
                    dt = (time.perf_counter() - ts) * 1000.0
                    with lock:
                        # The worker always processes the newest job (the main
                        # loop overwrites state["job"]), so a completed result
                        # is published even if newer frames arrived meanwhile:
                        # the main loop pastes it with the *current* frame
                        # alignment / guards identity, keeping the preview
                        # refreshed at the model's speed (~2-4 updates/s).
                        state["result"] = (bgr_fake, M, face)
                        state["swaps"] += 1
                        state["swap_ms"] = 0.8 * state["swap_ms"] + 0.2 * dt
                except Exception:
                    pass

        worker_thread = None
        if swap_async and dlc_async is None:
            worker_thread = threading.Thread(target=worker, name="faceswap-webcam-worker", daemon=True)
            worker_thread.start()

        def look_face(frame_bgr, tracked):
            """TrackedFace -> insightface Face with current-frame 2d106 landmarks."""
            from insightface.app.common import Face
            lf = Face(bbox=tracked.bbox, kps=tracked.kps,
                      det_score=float(getattr(tracked, "det_score", 0.0)))
            if look_landmarks:
                if dlc_use and dlc_bridge is not None:
                    try:
                        dlc_bridge.ensure_landmarks(frame_bgr, [lf])
                    except Exception:
                        pass
                else:
                    engine._ensure_look_landmarks(frame_bgr, [lf], look_opts)
            return lf

        # --- main loop ---
        frames = 0
        fps = 0.0
        t_prev = time.time()
        last_frame_gray = None
        track_rate = 0
        prev_out = None
        status(_wtr("Камера запущена. q или ESC — выход."))
        while True:
            if stop.is_set():
                break
            ok, frame = cap.read()
            if not ok or frame is None:
                break
            if mirror:
                frame = cv2.flip(frame, 1)

            face = tracker.update(frame, detect_one)
            out = frame
            swapped = False
            if face is not None:
                if dlc_use and dlc_bridge is not None:
                    # Real Deep-Live-Cam live path: AsyncLiveSwapper (or sync
                    # swap_face) for swap + paste-back, then DLC sharpening /
                    # temporal interpolation and optional GFPGAN.
                    lf = None
                    try:
                        lf = look_face(frame, face)
                    except Exception:
                        lf = None
                    if lf is not None:
                        ts = time.perf_counter()
                        try:
                            if dlc_async is not None:
                                out, swapped_now = dlc_bridge.async_live_swap(
                                    source_face, lf, frame, dlc_async
                                )
                            else:
                                out, swapped_now = dlc_bridge.live_swap(
                                    source_face, lf, frame
                                )
                            if swapped_now:
                                swapped = True
                                with lock:
                                    state["swaps"] += 1
                                    state["swap_ms"] = (
                                        0.8 * state["swap_ms"]
                                        + 0.2 * (time.perf_counter() - ts) * 1000.0
                                    )
                            if (float(getattr(look_opts, "sharpness", 0.0) or 0.0) > 0.0
                                    or bool(getattr(look_opts, "interpolation", False))):
                                out = dlc_bridge.post_process(out, [lf])
                            if enhancer:
                                out = dlc_bridge.enhance_live(out, [lf])
                        except Exception:
                            out = frame
                    else:
                        # No usable face this frame: drop stale async result
                        # and reset DLC temporal interpolation state.
                        try:
                            if dlc_async is not None:
                                dlc_async.clear()
                            dlc_bridge.reset_live_state()
                        except Exception:
                            pass
                elif look_opts is not None:
                    # Legacy DLC-look path: swap (sync) or paste the cached async
                    # result with the current frame's alignment, then apply
                    # the look (mask, mouth, Poisson, opacity, sharpness...).
                    lf = None
                    try:
                        lf = look_face(frame, face)
                    except Exception:
                        lf = None
                    if lf is not None:
                        if swap_async:
                            with lock:
                                if state["job"] is None:
                                    state["job"] = (frame.copy(), lf)
                                    state["generation"] += 1
                                result = state["result"]
                            if result is not None:
                                bgr_fake, M_saved, result_face = result
                                try:
                                    from dlc_look import (
                                        alignment_for, is_same_target, paste_with_look,
                                    )
                                    if is_same_target(result_face, lf):
                                        M_cur = alignment_for(frame, lf, bgr_fake.shape[0])
                                        out = paste_with_look(
                                            frame, bgr_fake,
                                            M_cur if M_cur is not None else M_saved,
                                            lf, look_opts,
                                        )
                                        swapped = True
                                except Exception:
                                    out = frame
                        else:
                            try:
                                from dlc_look import swap_with_look
                                out = swap_with_look(
                                    frame, engine.swapper, source_face, lf,
                                    look_opts, original_frame=frame,
                                    dml_lock=engine._dml_lock,
                                )
                                swapped = True
                            except Exception:
                                out = frame
                elif swap_async:
                    with lock:
                        if state["job"] is None:
                            state["job"] = (frame.copy(), face)
                            state["generation"] += 1
                        result = state["result"]
                    if result is not None:
                        bgr_fake, M = result[0], result[1]
                        # Only paste a cached result that belongs to the same
                        # face currently on screen (a detector jump to another
                        # person must not reuse the previous alignment).
                        same = True
                        try:
                            from dlc_look import is_same_target
                            same = is_same_target(result[2] if len(result) > 2 else None, face)
                        except Exception:
                            same = True
                        if same:
                            out = _paste_result(frame, bgr_fake, M, face, color_match=color_match)
                            swapped = True
                else:
                    try:
                        bgr_fake, M = engine.swapper.get(frame, face, source_face, paste_back=False)
                        out = _paste_result(frame, bgr_fake, M, face, color_match=color_match)
                        swapped = True
                    except Exception:
                        out = frame
                if enhancer and not dlc_use and not (
                    look_opts is not None and getattr(look_opts, "enhance", False)
                ):
                    try:
                        out = engine._enhance(out, [face])
                    except Exception:
                        pass

            # DLC-style temporal interpolation (after swap/post-processing,
            # before the FPS overlay so the overlay stays sharp).
            if look_opts is not None and not dlc_use:
                try:
                    from dlc_look import temporal_blend
                    if look_opts.interpolation and swapped:
                        out = temporal_blend(prev_out, out, look_opts.interpolation_weight)
                        prev_out = out
                    elif face is None:
                        prev_out = None
                except Exception:
                    pass

            now = time.time()
            dt = now - t_prev
            t_prev = now
            if dt > 0:
                fps = 0.9 * fps + 0.1 * (1.0 / dt)
            if show_fps:
                label = f"{fps:.1f} fps"
                with lock:
                    swaps = state["swaps"]
                    swap_ms = state["swap_ms"]
                if swaps:
                    label += f" | swap {swap_ms:.0f} ms"
                label += " | q/ESC - exit"
                cv2.putText(out, label, (10, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.62,
                            (0, 0, 0), 4, cv2.LINE_AA)
                cv2.putText(out, label, (10, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.62,
                            (90, 255, 120), 1, cv2.LINE_AA)

            if vcam is not None:
                try:
                    vcam.send(out)
                except Exception as exc:
                    raise VirtualCameraError(_wtr("Виртуальная камера: %s", exc)) from exc
            if frame_cb is not None:
                try:
                    frame_cb(out, fps)
                except Exception:
                    pass
            if window_created:
                try:
                    cv2.imshow(window_name, out)
                    key = cv2.waitKey(1) & 0xFF
                except Exception:
                    key = 27
                if key in (ord("q"), ord("Q"), 27):
                    break
            frames += 1

        worker_stop.set()
        if worker_thread is not None:
            worker_thread.join(timeout=2.0)
        if dlc_async is not None:
            try:
                dlc_async.close()
            except Exception:
                pass
            dlc_async = None
        res.ok = frames > 0
        res.frames = frames
        res.elapsed_s = time.time() - t0
        res.fps = frames / max(res.elapsed_s, 1e-6)
        with lock:
            res.faces_swapped = int(state["swaps"])
            swap_ms = float(state["swap_ms"])
        res.meta = {
            "tracker": dict(tracker.stats),
            "swap_ms": round(swap_ms, 1),
            "virtual_cam": bool(vcam is not None),
            "virtual_frames": int(vcam.frames) if vcam is not None else 0,
            "output_mode": "obs" if vcam is not None else "preview",
            "mirror": mirror,
            "detect_every": detect_every,
        }
        res.message = (
            _wtr("Камера остановлена: %d кадров, %.1f с, %.1f fps, свапов: %d",
                 frames, res.elapsed_s, res.fps, res.faces_swapped)
            if res.ok else _wtr("Камера не отдала ни одного кадра")
        )
        return res
    except Exception as exc:
        res.message = _wtr("Ошибка камеры: %s", exc)
        res.error = str(exc)
        return res
    finally:
        try:
            if dlc_async is not None:
                dlc_async.close()
        except Exception:
            pass
        try:
            if cap is not None:
                cap.release()
        except Exception:
            pass
        try:
            if vcam is not None:
                vcam.close()
        except Exception:
            pass
        if window_created:
            try:
                cv2.destroyWindow(window_name)
                cv2.waitKey(1)
            except Exception:
                pass


__all__ = [
    "run_webcam", "LiveFaceTracker", "TrackedFace", "VirtualCameraOutput",
    "VirtualCameraError", "list_cameras_detailed", "physical_cameras",
    "virtual_camera_available", "virtual_camera_display_name",
    "virtual_camera_receiver_hint",
]
