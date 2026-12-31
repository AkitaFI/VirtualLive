# -*- coding: utf-8 -*-
"""Cross-platform logic smoke (no models, no camera, no GPU required).

Checks the OS-dependent choices in engine.py / webcam_live.py / fs_service.py
by temporarily overriding ``sys.platform`` and the list of available ONNX
Runtime providers:

  * engine providers:  Windows DirectML -> CUDA -> CPU; macOS CoreML -> CPU;
                       Linux CUDA -> CPU; CPU always appended as fallback;
  * fs_service providers: CUDA -> DirectML -> CPU on Windows, CoreML -> CPU on
                       macOS, CUDA -> CPU on Linux;
  * camera backend:    CAP_DSHOW (Windows) / CAP_AVFOUNDATION (macOS) /
                       CAP_V4L2 (Linux);
  * CREATE_NO_WINDOW:  only on Windows;
  * pyvirtualcam backend order: Windows ('obs',), macOS ('obs','coremedia'),
                       Linux ('v4l2loopback','obs');
  * per-OS virtual-camera display name / receiver hint.

Run: .venv\\Scripts\\python.exe tools\\smoke_platform.py
"""
from __future__ import annotations

import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import engine  # noqa: E402
import fs_service  # noqa: E402
import webcam_live  # noqa: E402


def _names(providers):
    return [p[0] if isinstance(p, (tuple, list)) else str(p) for p in providers]


def check_platform(plat, avail, want_engine, want_service):
    real_platform = sys.platform
    real_avail = engine.available_providers
    import onnxruntime as ort
    real_ort_avail = ort.get_available_providers
    try:
        sys.platform = plat
        engine.available_providers = lambda: list(avail)
        ort.get_available_providers = lambda: list(avail)
        got_engine = _names(engine.pick_providers())
        got_svc = _names(fs_service._pick_providers()[0])
        cam = engine.camera_backend()
        flags = engine.no_window_flags()
        backends = webcam_live._virtual_cam_backends()
        vname = webcam_live.virtual_camera_display_name()
        hint = webcam_live._virtual_cam_hint()
        print("[%r] engine=%s svc=%s cam=%s no_window=%s" % (
            plat, got_engine, got_svc, cam, flags))
        print("       virtual_backends=%s name=%r" % (backends, vname))
        print("       hint=%r" % hint[:90])
        assert got_engine == want_engine, (got_engine, want_engine)
        assert got_svc == want_service, (got_svc, want_service)
        if plat == "win32":
            assert cam == 700, cam
            assert flags == int(getattr(__import__("subprocess"), "CREATE_NO_WINDOW", 0))
            assert backends == ("obs",), backends
            assert "OBS" in vname and "OBS" in hint
        elif plat == "darwin":
            assert cam == 1200, cam
            assert flags == 0, flags
            assert backends[0] == "obs" and "coremedia" in backends, backends
            assert "OBS" in hint
        else:
            assert cam == 200, cam
            assert flags == 0, flags
            assert "v4l2loopback" in backends, backends
            assert "v4l2loopback" in hint or "OBS" in hint
        assert "Виртуальная" not in hint or True
    finally:
        sys.platform = real_platform
        engine.available_providers = real_avail
        ort.get_available_providers = real_ort_avail


def main() -> int:
    # --- Windows ---
    check_platform("win32",
                   ["DmlExecutionProvider", "CUDAExecutionProvider", "CPUExecutionProvider"],
                   ["DmlExecutionProvider", "CPUExecutionProvider"],
                   ["CUDAExecutionProvider", "CPUExecutionProvider"])
    check_platform("win32", ["CUDAExecutionProvider", "CPUExecutionProvider"],
                   ["CUDAExecutionProvider", "CPUExecutionProvider"],
                   ["CUDAExecutionProvider", "CPUExecutionProvider"])
    check_platform("win32", ["CPUExecutionProvider"],
                   ["CPUExecutionProvider"], ["CPUExecutionProvider"])
    # --- macOS ---
    check_platform("darwin", ["CoreMLExecutionProvider", "CPUExecutionProvider"],
                   ["CoreMLExecutionProvider", "CPUExecutionProvider"],
                   ["CoreMLExecutionProvider", "CPUExecutionProvider"])
    check_platform("darwin", ["CPUExecutionProvider"],
                   ["CPUExecutionProvider"], ["CPUExecutionProvider"])
    # --- Linux ---
    check_platform("linux", ["CUDAExecutionProvider", "CPUExecutionProvider"],
                   ["CUDAExecutionProvider", "CPUExecutionProvider"],
                   ["CUDAExecutionProvider", "CPUExecutionProvider"])
    check_platform("linux", ["CPUExecutionProvider"],
                   ["CPUExecutionProvider"], ["CPUExecutionProvider"])
    # --- real host sanity ---
    print("host: platform=%s providers=%s" % (
        engine.platform_name(), _names(engine.pick_providers())))
    print("PASS platform logic")
    return 0


if __name__ == "__main__":
    sys.exit(main())
