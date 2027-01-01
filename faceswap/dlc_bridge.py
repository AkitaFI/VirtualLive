# -*- coding: utf-8 -*-
"""Bridge between VirtualLive and the vendored Deep-Live-Cam pipeline.

``faceswap/dlc/`` contains the actual processing modules of Deep-Live-Cam
(upstream hacksider/Deep-Live-Cam 2.2, AGPL-3.0, see ``dlc/LICENSE`` and
``dlc/README.md``).  This module is the only place that touches their global
state: it configures model paths, execution providers, threading options and
the per-job look options, then runs their photo / video / live functions.

Why a bridge at all
-------------------
VirtualLive's UI (``fs_tab.py``), engine (``engine.py``), webcam loop
(``webcam_live.py``) and Colab HTTP service (``fs_service.py``) keep their
existing public API (``LookOptions``, ``SwapResult``, ``FaceSwapEngine``).
With the DLC pipeline selected (the default; ``look.mask_mode == "dlc"``), the
bridge maps those options onto DLC's ``dlc.modules.globals`` switches and calls
DLC's own code:

* photo  -> DLC swap model + ``swap_face`` (fast paste-back, forehead/mouth
            masks, Poisson, opacity, sharpness) + GFPGAN enhancer
* video  -> ``processors.frame.core.process_video_in_memory`` (FFmpeg pipes,
            DLC's per-frame pipeline incl. interpolation/sharpness)
* webcam -> ``face_swapper.AsyncLiveSwapper`` + ``paste_swapped_face`` +
            ``face_swapper.apply_post_processing`` (DLC's own live path)

Legacy VirtualLive mask modes (``feather``, ``multiband``, ``insightface``)
are still served by ``dlc_look.py`` so users can compare / fall back.

Model files (never shipped in the repo) are expected in ``faceswap/models``:
``inswapper_128.onnx``, ``buffalo_l/`` (flat layout) and optionally
``gfpgan-1024.onnx``.  ``VL_FS_MODELS`` / ``FS_MODELS`` override the directory.
"""
from __future__ import annotations

import logging
import os
import sys
import threading
import time
from typing import Callable, List, Optional, Sequence, Tuple

import cv2
import numpy as np

_LOG = logging.getLogger("faceswap.dlc_bridge")

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

# Mask modes that use the DLC paste-back (the rest stay on legacy dlc_look).
DLC_MASK_MODES = ("dlc",)


class Cancelled(Exception):
    """Raised when the caller's cancel_event fired during a DLC job."""


def is_dlc_look(look) -> bool:
    """True when a LookOptions/dict requests the real DLC paste-back."""
    if look is None:
        return True
    mode = getattr(look, "mask_mode", None)
    if mode is None and isinstance(look, dict):
        mode = look.get("mask_mode")
    return str(mode or "dlc").strip().lower() in DLC_MASK_MODES


def _import_dlc():
    """Import the vendored package lazily so legacy-only usage never loads it."""
    import dlc.modules.globals as g
    import dlc.modules.paths as paths
    from dlc.modules import face_analyser, utilities
    from dlc.modules.processors.frame import face_swapper, face_enhancer
    return g, paths, face_analyser, face_swapper, face_enhancer, utilities


def _models_dir(extra: Optional[str] = None) -> str:
    """Resolve the directory that holds inswapper / buffalo_l / gfpgan."""
    for cand in (
        (extra or "").strip(),
        (os.environ.get("VL_FS_MODELS") or "").strip(),
        (os.environ.get("FS_MODELS") or "").strip(),
        os.path.join(HERE, "models"),
    ):
        if cand and os.path.isdir(cand):
            return os.path.abspath(cand)
    return os.path.join(HERE, "models")


def _providers(providers: Optional[Sequence[object]]) -> List[object]:
    if providers:
        return list(providers)
    try:
        from engine import pick_providers

        return list(pick_providers())
    except Exception:
        return ["CPUExecutionProvider"]


def _provider_names(providers: Sequence[object]) -> List[str]:
    return [p[0] if isinstance(p, (tuple, list)) else str(p) for p in providers]


def _is_dml(providers: Sequence[object]) -> bool:
    return any(name == "DmlExecutionProvider" for name in _provider_names(providers))


def configure(
    providers: Optional[Sequence[object]] = None,
    models_dir: Optional[str] = None,
    det_size: int = 640,
    temp_root: Optional[str] = None,
    log: Optional[Callable[[str], None]] = None,
) -> List[object]:
    """Point the DLC modules at VirtualLive's models, providers and options.

    Safe to call repeatedly (e.g. per job or when the user changes settings).
    Returns the effective provider list.
    """
    g, paths, face_analyser, face_swapper, face_enhancer, utilities = _import_dlc()

    mdir = _models_dir(models_dir)
    provs = _providers(providers)
    paths.set_models_dir(mdir)
    face_swapper.models_dir = mdir
    face_enhancer.models_dir = mdir

    g.execution_providers = list(provs)
    g.execution_threads = None
    g.max_memory = None
    g.det_size = int(det_size or 640)
    # VirtualLive never exposes face mapping / NSFW filtering / GPEN.  Clear
    # any upstream state that could enable them.
    g.map_faces = False
    g.nsfw_filter = False
    g.many_faces = False
    g.keep_fps = True
    g.keep_audio = True
    g.keep_frames = False
    g.video_encoder = "libx264"
    g.video_quality = 20
    g.log_level = "error"
    g.headless = True
    g.show_fps = False
    g.live_mirror = False
    g.live_async_swap = False
    paths.set_temp_root(temp_root or "")

    state_key = (mdir, tuple(_provider_names(provs)), int(det_size or 640))
    if getattr(configure, "_state", None) != state_key:
        prev = getattr(configure, "_state", None)
        configure._state = state_key  # type: ignore[attr-defined]
        if prev is None or prev[2] != state_key[2]:
            # insightface fixes the detector input size at prepare() time.
            face_analyser.reset_face_analyser()
        if prev is None or prev[:2] != state_key[:2]:
            face_swapper.FACE_SWAPPER = None
            face_enhancer.FACE_ENHANCER = None

    # Status/progress messages from DLC modules go to VirtualLive's logger.
    try:
        from dlc.modules import core as dlc_core

        if log is not None:
            dlc_core.set_listener(lambda msg, scope: log(f"[{scope}] {msg}"))
    except Exception:
        pass
    return provs


# ---------------------------------------------------------------------------
# Options mapping (VirtualLive LookOptions -> DLC globals)
# ---------------------------------------------------------------------------
def apply_options(look, which: str = "largest") -> None:
    """Copy VirtualLive look settings into ``dlc.modules.globals``."""
    g, paths, face_analyser, face_swapper, face_enhancer, utilities = _import_dlc()

    def _get(name, default):
        if look is None:
            return default
        if isinstance(look, dict):
            return look.get(name, default)
        return getattr(look, name, default)

    g.many_faces = str(which or "largest").lower() == "all"
    g.map_faces = False
    g.forehead_height = float(_get("forehead_height", 1.0) or 1.0)
    g.mouth_mask = bool(_get("mouth_mask", False))
    g.mouth_mask_size = float(_get("mouth_mask_size", 0.0) or 0.0)
    g.show_mouth_mask_box = False
    g.poisson_blend = bool(_get("poisson_blend", False))
    g.opacity = float(_get("opacity", 1.0))
    g.sharpness = float(_get("sharpness", 0.0) or 0.0)
    # DLC "frame interpolation" (temporal smoothing): enabled only for video
    # and webcam; photo callers switch it off right after.
    g.enable_interpolation = bool(_get("interpolation", False))
    g.interpolation_weight = float(_get("interpolation_weight", 0.2) or 0.2)
    g.color_correction = False
    g.frame_processors = ["face_swapper"]
    g.fp_ui = {"face_enhancer": False, "face_enhancer_gpen256": False,
               "face_enhancer_gpen512": False}


def _reset_frame_state() -> None:
    """Reset DLC's per-video temporal state."""
    g, paths, face_analyser, face_swapper, face_enhancer, utilities = _import_dlc()
    try:
        face_swapper.PREVIOUS_FRAME_RESULT = None
    except Exception:
        pass


def share_resources(app=None, swapper=None) -> None:
    """Reuse already-loaded InsightFace analyser / inswapper inside the DLC modules.

    Avoids loading buffalo_l and inswapper_128 twice (one copy in VirtualLive's
    engine, one in DLC) when both the legacy and DLC paths are used in one run.
    """
    g, paths, face_analyser, face_swapper, face_enhancer, utilities = _import_dlc()
    if app is not None:
        # DLC's analyser needs landmark_2d_106; the engine loads it on demand.
        try:
            face_analyser.FACE_ANALYSER = app
        except Exception:
            pass
    if swapper is not None:
        try:
            face_swapper.FACE_SWAPPER = swapper
        except Exception:
            pass


def ensure_landmarks_model(app=None) -> bool:
    """Make sure DLC's analyser has the 2d106 landmark model ready.

    VirtualLive's engine loads FaceAnalysis with only detection+recognition;
    DLC's forehead/mouth masks and GFPGAN's 106-point fallback need the
    landmark_2d_106 model.  Load it into the shared analyser on demand.
    """
    g, paths, face_analyser, face_swapper, face_enhancer, utilities = _import_dlc()
    target = app or face_analyser.FACE_ANALYSER
    if target is None:
        target = face_analyser.get_face_analyser()
    models = getattr(target, "models", None)
    if models is None:
        return False
    if "landmark_2d_106" in models and models["landmark_2d_106"] is not None:
        return True
    import glob
    from insightface import model_zoo

    mdir = getattr(target, "model_dir", None) or os.path.join(paths.MODELS_DIR, "buffalo_l")
    cands = glob.glob(os.path.join(mdir, "*2d106*"))
    if not cands:
        return False
    try:
        lmk = model_zoo.get_model(cands[0], providers=g.execution_providers)
        if lmk is not None:
            models["landmark_2d_106"] = lmk
            return True
    except Exception as exc:  # pragma: no cover - optional model
        _LOG.debug("landmark_2d_106 load failed: %s", exc)
    return False


def swap_faces(
    frame: np.ndarray,
    source_face,
    targets,
    look=None,
    enhancer: bool = False,
) -> np.ndarray:
    """Swap ``targets`` in one frame via DLC's ``swap_face`` + GFPGAN enhancer."""
    g, paths, face_analyser, face_swapper, face_enhancer, utilities = _import_dlc()
    if not targets:
        return frame
    # Per-frame callers (engine._swap_frame, fs_service) pass the look here.
    if look is not None:
        apply_options(look, which="all" if len(targets) > 1 else "largest")
    ensure_landmarks_model()
    out = frame
    for face in targets:
        out = face_swapper.swap_face(source_face, face, out)
    if enhancer:
        try:
            out = face_enhancer.enhance_face(out, detected_faces=list(targets))
        except Exception as exc:  # pragma: no cover - optional
            _LOG.debug("enhancer failed: %s", exc)
    return out


def enhance_face(frame: np.ndarray, faces) -> np.ndarray:
    """GFPGAN face enhancement through DLC's enhancer module."""
    g, paths, face_analyser, face_swapper, face_enhancer, utilities = _import_dlc()
    if not faces:
        return frame
    return face_enhancer.enhance_face(frame, detected_faces=list(faces))


# ---------------------------------------------------------------------------
# Face helpers (source faces, landmarks, face selection)
# ---------------------------------------------------------------------------
def _sort_largest(faces) -> List[object]:
    return sorted(faces or [], key=lambda f: float(
        (f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1])), reverse=True)


def source_faces(source_path: str, det_size: int = 640):
    """Detect faces on the source image; returns (img, faces largest-first)."""
    g, paths, face_analyser, face_swapper, face_enhancer, utilities = _import_dlc()
    img = face_swapper.imread_unicode(source_path)
    if img is None:
        raise RuntimeError(f"cannot read source image: {source_path}")
    faces = _sort_largest(face_analyser.get_many_faces(img))
    return img, faces


def target_faces(frame: np.ndarray, which: str = "largest", landmarks: bool = False) -> List[object]:
    """Detect target faces on a frame (DLC detector + recognition)."""
    g, paths, face_analyser, face_swapper, face_enhancer, utilities = _import_dlc()
    if landmarks:
        ensure_landmarks_model()
    faces = _sort_largest(face_analyser.get_many_faces(frame))
    if str(which or "largest").lower() == "all":
        return faces
    return faces[:1]


def detect_live(frame: np.ndarray, which: str = "largest", landmarks: bool = False):
    """Fast detection-only pass for the webcam loop (DLC's live path).

    Uses DLC's detection-only helpers (no recognition model) and attaches
    2d106 landmarks only when the active options need them.  ``which="largest"``
    returns the biggest face (VirtualLive's "largest" semantics); DLC's own
    ``detect_one_face_fast`` would pick the leftmost one.
    """
    g, paths, face_analyser, face_swapper, face_enhancer, utilities = _import_dlc()
    if landmarks:
        ensure_landmarks_model()
    faces = face_analyser.detect_many_faces_fast(frame) or []
    faces = _sort_largest(faces)
    if landmarks and faces:
        try:
            face_analyser.ensure_landmarks(frame, faces)
        except Exception:
            pass
    if str(which or "largest").lower() == "all":
        return faces
    return faces[:1]


def ensure_landmarks(frame: np.ndarray, faces) -> None:
    """Attach 2d106 landmarks when the active options need them."""
    g, paths, face_analyser, face_swapper, face_enhancer, utilities = _import_dlc()
    if not faces or not face_analyser.masking_needs_landmarks():
        return
    face_analyser.ensure_landmarks(frame, faces)


def prepare_for_source(source_path: str, face_index: int = 0, det_size: int = 640):
    """Detect source faces and return the selected face (largest-first)."""
    img, faces = source_faces(source_path, det_size=det_size)
    if not faces:
        raise RuntimeError(
            "No face found on the source photo. Try another photo "
            "(face larger, frontal, good light)."
        )
    idx = max(0, min(int(face_index or 0), len(faces) - 1))
    return faces[idx], img


# ---------------------------------------------------------------------------
# Photo
# ---------------------------------------------------------------------------
def swap_photo(
    src_path: str,
    dst_path: str,
    out_path: str,
    which: str = "largest",
    det_size: int = 640,
    face_index: int = 0,
    look=None,
    enhancer: bool = False,
    providers: Optional[Sequence[object]] = None,
    models_dir: Optional[str] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
    log: Optional[Callable[[str], None]] = None,
    source_face=None,
    app=None,
    swapper=None,
) -> int:
    """Swap one photo with the DLC pipeline; returns the number of swapped faces."""
    g, paths, face_analyser, face_swapper, face_enhancer, utilities = _import_dlc()
    configure(providers=providers, models_dir=models_dir, det_size=det_size, log=log)
    apply_options(look, which=which)
    g.enable_interpolation = False  # single photo: no previous frame
    _reset_frame_state()
    share_resources(app=app, swapper=swapper)
    if face_analyser.masking_needs_landmarks():
        ensure_landmarks_model(app)

    if progress_cb:
        progress_cb(0.10, "DLC: source face…")
    if source_face is None:
        source_face, _src_img = prepare_for_source(src_path, face_index, det_size)

    target = face_swapper.imread_unicode(dst_path)
    if target is None:
        raise RuntimeError(f"cannot read target image: {dst_path}")
    if progress_cb:
        progress_cb(0.30, "DLC: detecting target faces…")
    faces = _sort_largest(face_analyser.get_many_faces(target))
    if not faces:
        raise RuntimeError(
            "No face found on the target photo. Try another photo "
            "or the higher detection size."
        )
    targets = faces if g.many_faces else faces[:1]

    if progress_cb:
        progress_cb(0.50, "DLC: swapping…")
    out = target
    for f in targets:
        out = face_swapper.swap_face(source_face, f, out)

    if enhancer:
        if progress_cb:
            progress_cb(0.80, "DLC: GFPGAN enhancer…")
        out = face_enhancer.enhance_face(out, detected_faces=faces)

    if progress_cb:
        progress_cb(0.95, "DLC: saving…")
    if not face_swapper.imwrite_unicode(out_path, out):
        raise RuntimeError(f"cannot save result: {out_path}")
    return len(targets)


# ---------------------------------------------------------------------------
# Video (in-memory FFmpeg pipes, DLC's own pipeline)
# ---------------------------------------------------------------------------
def swap_video(
    src_path: str,
    target_path: str,
    out_path: str,
    which: str = "largest",
    det_size: int = 640,
    face_index: int = 0,
    look=None,
    enhancer: bool = False,
    providers: Optional[Sequence[object]] = None,
    models_dir: Optional[str] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    temp_root: Optional[str] = None,
    log: Optional[Callable[[str], None]] = None,
    source_face=None,
    app=None,
    swapper=None,
) -> Tuple[bool, int]:
    """Run DLC's in-memory video pipeline (FFmpeg decode -> swap -> encode).

    Returns ``(ok, frames_written)``.  Raises :class:`Cancelled` when the
    cancel event fires.
    """
    g, paths, face_analyser, face_swapper, face_enhancer, utilities = _import_dlc()
    from dlc.modules.processors.frame import core as frame_core

    provs = configure(providers=providers, models_dir=models_dir, det_size=det_size,
                      temp_root=temp_root, log=log)
    apply_options(look, which=which)
    _reset_frame_state()
    share_resources(app=app, swapper=swapper)
    if face_analyser.masking_needs_landmarks() or enhancer:
        ensure_landmarks_model(app)

    if source_face is None:
        source_face, _src_img = prepare_for_source(src_path, face_index, det_size)

    out_path = os.path.abspath(out_path)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    work = temp_root or os.path.join(os.path.dirname(out_path), "dlc_work")
    os.makedirs(work, exist_ok=True)
    paths.set_temp_root(work)

    g.source_path = os.path.abspath(src_path)
    g.target_path = os.path.abspath(target_path)
    g.output_path = out_path
    g.keep_fps = True
    g.keep_audio = True
    g.keep_frames = False

    processors = ["face_swapper"]
    if enhancer:
        processors = ["face_swapper", "face_enhancer"]
        g.fp_ui["face_enhancer"] = True
    g.frame_processors = processors
    frame_core.FRAME_PROCESSORS_MODULES = []
    frame_core.get_frame_processors_modules(processors)

    fps_str = utilities.get_processing_fps_ratio(target_path)
    fps = utilities.detect_fps(target_path)
    total_frames = utilities.estimate_frame_count(target_path, fps)

    def picker(frame):
        faces = _sort_largest(face_analyser.get_many_faces(frame))
        return faces[0] if faces else None

    def _progress(fraction: float) -> None:
        if progress_cb is None:
            return
        try:
            progress_cb(0.05 + 0.75 * max(0.0, min(1.0, fraction)),
                        "DLC: swapping video frames…")
        except Exception:
            pass

    t0 = time.time()
    if progress_cb:
        progress_cb(0.05, "DLC: decoding and swapping video…")

    ok = frame_core.process_video_in_memory(
        g.source_path, g.target_path, fps, fps_str,
        source_face=source_face or None,
        target_picker=picker,
        progress_cb=_progress,
        cancel_event=cancel_event,
        pipeline_detect=not _is_dml(provs),
    )
    if cancel_event is not None and cancel_event.is_set():
        try:
            utilities.clean_temp(g.target_path)
        except Exception:
            pass
        raise Cancelled()
    if not ok:
        try:
            utilities.clean_temp(g.target_path)
        except Exception:
            pass
        return False, 0

    if progress_cb:
        progress_cb(0.82, "DLC: audio mux and finalization…")
    finalized = utilities.finalize_output(g.target_path, g.output_path)
    if not os.path.isfile(g.output_path):
        tmp_out = utilities.get_temp_output_path(g.target_path)
        if os.path.isfile(tmp_out):
            utilities.move_temp(g.target_path, g.output_path)
    try:
        utilities.clean_temp(g.target_path)
    except Exception:
        pass

    n_out, _fps = _video_frames_and_fps(g.output_path)
    if progress_cb:
        progress_cb(0.97, "DLC: done")
    return bool(os.path.isfile(g.output_path)), int(n_out or total_frames or 0)


def _video_frames_and_fps(path: str) -> Tuple[int, float]:
    n = 0
    fps = 0.0
    cap = None
    try:
        cap = cv2.VideoCapture(path)
        if cap.isOpened():
            fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
            while True:
                ok, _frame = cap.read()
                if not ok:
                    break
                n += 1
    except Exception:
        return 0, 0.0
    finally:
        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass
    return n, fps


# ---------------------------------------------------------------------------
# Live (webcam) helpers: DLC async swap + DLC post-processing
# ---------------------------------------------------------------------------
def create_async_swapper():
    """Create a DLC ``AsyncLiveSwapper`` (the model loads in its own thread)."""
    g, paths, face_analyser, face_swapper, face_enhancer, utilities = _import_dlc()
    return face_swapper.AsyncLiveSwapper()


def _changed(before: np.ndarray, after: np.ndarray) -> bool:
    """True when ``after`` actually differs from ``before`` (a swap happened)."""
    try:
        if before is after:
            return False
        if before.shape != after.shape or before.dtype != after.dtype:
            return True
        return not np.array_equal(before, after)
    except Exception:
        return True


def live_swap(source_face, target_face, frame: np.ndarray):
    """Swap one webcam frame with DLC's sync ``swap_face`` path.

    Returns ``(out_frame, swapped)``; ``swapped`` is False when DLC had no
    model/face result yet and the frame passed through unchanged.
    """
    g, paths, face_analyser, face_swapper, face_enhancer, utilities = _import_dlc()
    before = np.ascontiguousarray(frame)
    out = face_swapper.swap_face(source_face, target_face, before.copy())
    return out, _changed(before, out)


def async_live_swap(source_face, target_face, frame: np.ndarray, async_swapper):
    """Swap/paste one webcam frame using DLC's ``AsyncLiveSwapper``.

    Returns ``(out_frame, swapped)`` (see :func:`live_swap`).
    """
    g, paths, face_analyser, face_swapper, face_enhancer, utilities = _import_dlc()
    before = np.ascontiguousarray(frame)
    out = async_swapper.swap(source_face, target_face, before.copy())
    return out, _changed(before, out)


def paste_result(frame: np.ndarray, bgr_fake: np.ndarray, M: np.ndarray, target_face) -> np.ndarray:
    """Paste a pre-computed (async) swap result with DLC's paste-back."""
    g, paths, face_analyser, face_swapper, face_enhancer, utilities = _import_dlc()
    return face_swapper.paste_swapped_face(np.ascontiguousarray(frame).copy(),
                                           bgr_fake, M, target_face)


def post_process(frame: np.ndarray, faces) -> np.ndarray:
    """Apply DLC sharpening + temporal interpolation to a live/video frame."""
    g, paths, face_analyser, face_swapper, face_enhancer, utilities = _import_dlc()
    bboxes = []
    for f in faces or []:
        b = getattr(f, "bbox", None)
        if b is not None:
            bboxes.append(np.asarray(b).astype(int))
    return face_swapper.apply_post_processing(frame, bboxes)


def enhance_live(frame: np.ndarray, faces) -> np.ndarray:
    """Run DLC GFPGAN enhancer on a frame (for enhancer-enabled live mode)."""
    g, paths, face_analyser, face_swapper, face_enhancer, utilities = _import_dlc()
    try:
        return face_enhancer.enhance_face(frame, detected_faces=faces)
    except Exception as exc:  # pragma: no cover - optional
        _LOG.debug("enhancer failed: %s", exc)
        return frame


def reset_live_state() -> None:
    """Forget DLC's cached previous frame (temporal interpolation state)."""
    _reset_frame_state()


__all__ = [
    "Cancelled", "configure", "apply_options", "is_dlc_look", "share_resources",
    "ensure_landmarks_model", "source_faces", "target_faces", "detect_live",
    "prepare_for_source", "ensure_landmarks", "swap_faces", "enhance_face",
    "swap_photo", "swap_video", "create_async_swapper", "live_swap",
    "async_live_swap", "paste_result", "post_process", "enhance_live",
    "reset_live_state",
]
