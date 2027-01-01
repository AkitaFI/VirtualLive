# -*- coding: utf-8 -*-
"""VirtualLive — face swap engine (InsightFace + ONNX Runtime).

Supports:
  * photo -> photo swap
  * video -> video swap (audio preserved via bundled ffmpeg, if available)
  * webcam preview with asynchronous swap (experimental)

The module is UI-agnostic: the CustomTkinter tab in fs_tab.py and the smoke
tests in tools/ use the same FaceSwapEngine / run_webcam entry points.

Only local files under faceswap/ are used; nothing is uploaded anywhere.

Cross-platform (Windows / macOS / Linux):
  * providers: Windows DirectML -> CUDA -> CPU; macOS CoreML -> CPU;
    Linux CUDA -> CPU;
  * camera backends: DirectShow (Windows), AVFoundation (macOS), V4L2 (Linux);
  * paths: everything lives under the faceswap/ directory; the models dir can
    be overridden with ``VL_FS_MODELS`` / ``FS_MODELS`` (see vl/paths.py).
"""
from __future__ import annotations

import glob
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable, Dict, List, Optional, Sequence, Tuple

import cv2
import numpy as np

# Lazy localisation hook: engine messages are Russian templates; the app UI is
# English by default and asks for the localised text when available.  Kept
# optional so the engine also runs standalone without the ``vl`` package.
try:  # pragma: no cover - trivial import guard
    import os as _os
    import sys as _sys
    _ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
    if _ROOT not in _sys.path:
        _sys.path.insert(0, _ROOT)
    from vl import i18n as _i18n
except Exception:  # noqa: BLE001
    _i18n = None


def _tr(ru: str, *args) -> str:
    """Translate an engine log/status template (English default, RU on switch)."""
    try:
        if _i18n is None:
            return ru % args if args else ru
        return _i18n.trf(ru, *args) if args else _i18n.tr(ru)
    except Exception:  # noqa: BLE001
        try:
            return ru % args if args else ru
        except Exception:  # noqa: BLE001
            return ru

if TYPE_CHECKING:  # pragma: no cover - typing only (dlc_look is imported lazily)
    from dlc_look import LookOptions

# ---------------------------------------------------------------------------
# Paths (same defaults as vl/paths.py; the engine also works standalone/Colab)
# ---------------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _env_dir(name: str, default: str) -> str:
    val = (os.environ.get(name) or "").strip()
    return os.path.abspath(os.path.expanduser(val)) if val else default


MODELS_DIR = _env_dir("VL_FS_MODELS", _env_dir("FS_MODELS", os.path.join(BASE_DIR, "models")))
INSIGHTFACE_ROOT = os.path.join(MODELS_DIR, "insightface")
SWAPPER_PATH = os.path.join(MODELS_DIR, "inswapper_128.onnx")
BUFFALO_DIR = os.path.join(INSIGHTFACE_ROOT, "models", "buffalo_l")
OUTPUTS_DIR = os.path.join(BASE_DIR, "outputs")
SAMPLES_DIR = os.path.join(BASE_DIR, "samples")
LOGS_DIR = os.path.join(BASE_DIR, "logs")
ICON_ICO = os.path.join(BASE_DIR, "faceswap.ico")
ICON_PNG = os.path.join(BASE_DIR, "faceswap_icon.png")

IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff")
VIDEO_EXTS = (".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".wmv")

for _d in (OUTPUTS_DIR, LOGS_DIR):
    try:
        os.makedirs(_d, exist_ok=True)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Platform helpers
# ---------------------------------------------------------------------------
def platform_name() -> str:
    """'windows' | 'macos' | 'linux' (plain string, no extra imports)."""
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def is_windows() -> bool:
    return platform_name() == "windows"


def is_macos() -> bool:
    return platform_name() == "macos"


def is_linux() -> bool:
    return platform_name() == "linux"


def camera_backend() -> int:
    """Preferred OpenCV capture backend for this OS (0 = OpenCV default)."""
    try:
        if is_windows():
            return int(getattr(cv2, "CAP_DSHOW", 700))
        if is_macos():
            return int(getattr(cv2, "CAP_AVFOUNDATION", 1200))
        return int(getattr(cv2, "CAP_V4L2", 200))
    except Exception:
        return 0


def no_window_flags() -> int:
    """subprocess creation flags that hide a console window (Windows only)."""
    if platform_name() == "windows":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0) or 0)
    return 0


def provider_order() -> Tuple[str, ...]:
    """Execution-provider preference for the local engine on this OS.

    Windows: DirectML (AMD/Intel/NVIDIA via DX12) -> CUDA -> CPU.
    macOS:   CoreML (Neural Engine / Metal) -> CPU.
    Linux:   CUDA (onnxruntime-gpu) -> CPU.
    """
    p = platform_name()
    if p == "windows":
        return ("DmlExecutionProvider", "CUDAExecutionProvider")
    if p == "macos":
        return ("CoreMLExecutionProvider",)
    return ("CUDAExecutionProvider",)


# ---------------------------------------------------------------------------
# Helpers: Cyrillic-safe IO, ONNX providers, ffmpeg
# ---------------------------------------------------------------------------
def imread_unicode(path: str) -> Optional[np.ndarray]:
    """cv2.imread that also works with Cyrillic / non-ASCII paths."""
    if not path or not os.path.isfile(path):
        return None
    try:
        data = np.fromfile(path, dtype=np.uint8)
        if data.size == 0:
            return None
        return cv2.imdecode(data, cv2.IMREAD_COLOR)
    except Exception:
        return None


def imwrite_unicode(path: str, image: np.ndarray, quality: int = 95) -> bool:
    """cv2.imwrite that also works with Cyrillic / non-ASCII paths."""
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        ext = os.path.splitext(path)[1].lower() or ".jpg"
        if ext in (".jpg", ".jpeg"):
            params = [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)]
        elif ext == ".png":
            params = [int(cv2.IMWRITE_PNG_COMPRESSION), 3]
        else:
            params = []
        ok, buf = cv2.imencode(ext, image, params)
        if not ok:
            return False
        buf.tofile(path)
        return True
    except Exception:
        return False


def has_cyrillic(path: str) -> bool:
    try:
        path.encode("ascii")
        return False
    except UnicodeEncodeError:
        return True


def available_providers() -> List[str]:
    try:
        import onnxruntime as ort
        return list(ort.get_available_providers())
    except Exception:
        return []


def pick_providers(preferred: Optional[Sequence[str]] = None) -> List[object]:
    """Choose execution providers for this OS (first available wins).

    Windows: DirectML -> CUDA -> CPU; macOS: CoreML -> CPU; Linux: CUDA -> CPU.
    Returns a list suitable for onnxruntime.InferenceSession(providers=...) and
    insightface's FaceAnalysis(providers=...). CPU is always appended as fallback.
    """
    avail = available_providers()
    order = tuple(preferred) if preferred else provider_order()
    for name in order:
        if name not in avail:
            continue
        # DirectML/CUDA must be given as a tuple to enable the EP properly.
        if name in ("DmlExecutionProvider", "CUDAExecutionProvider"):
            return [(name, {}), "CPUExecutionProvider"]
        return [name, "CPUExecutionProvider"]
    return ["CPUExecutionProvider"]


def provider_label(providers: Sequence[object]) -> str:
    names = []
    for p in providers:
        names.append(p[0] if isinstance(p, (tuple, list)) else str(p))
    return " -> ".join(names)


def resolve_buffalo_dir(models_dir: Optional[str] = None) -> Optional[str]:
    """Find the buffalo_l directory under a face-swap models dir.

    Two layouts are supported:
      * ``<models>/buffalo_l``                     (installer / fs_bootstrap)
      * ``<models>/insightface/models/buffalo_l``  (legacy local layout)
    Returns the directory containing ``det_10g.onnx`` or None.
    """
    root = models_dir or MODELS_DIR
    cands = [
        os.path.join(root, "buffalo_l"),
        os.path.join(root, "insightface", "models", "buffalo_l"),
        os.path.join(root, "models", "buffalo_l"),
    ]
    for cand in cands:
        if os.path.isfile(os.path.join(cand, "det_10g.onnx")):
            return cand
    return None


def find_ffmpeg() -> Optional[str]:
    """Locate ffmpeg: bundled imageio-ffmpeg binary first, then PATH."""
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and os.path.isfile(exe):
            return exe
    except Exception:
        pass
    exe = shutil.which("ffmpeg")
    return exe or None


def _run(cmd: List[str], timeout: int = 900) -> Tuple[int, str]:
    """Run a command without opening a console window; returns (rc, stderr tail)."""
    kwargs: Dict[str, object] = {}
    flags = no_window_flags()
    if flags:
        kwargs["creationflags"] = flags
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            **kwargs,
        )
        err = proc.stderr.decode("utf-8", errors="replace")
        return proc.returncode, err
    except Exception as exc:  # pragma: no cover - defensive
        return 1, str(exc)


def mux_video(silent_video: str, original_video: str, out_path: str,
              progress_cb: Optional[Callable[[float, str], None]] = None) -> bool:
    """Re-encode a silent swapped video with ffmpeg (H.264) and keep audio.

    Falls back to moving the OpenCV-written (mp4v) file when ffmpeg is missing
    or fails. Returns True when the final file exists.
    """
    ffmpeg = find_ffmpeg()
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    if ffmpeg:
        if progress_cb:
            progress_cb(0.97, _tr("Кодирование видео (H.264) и добавление звука…"))
        # Keep the exact frame count: "-t <video duration>" instead of
        # "-shortest" (with -shortest, AAC priming/kt padding on some audio
        # tracks can drop the last video frame; measured 18->17 and 72->71).
        n_frames, fps = _video_frames_and_fps(silent_video)
        base = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", silent_video, "-i", original_video,
            "-map", "0:v:0", "-map", "1:a?",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "160k",
            "-movflags", "+faststart",
        ]
        if n_frames > 0 and fps > 0:
            base += ["-t", f"{n_frames / fps:.6f}"]
        rc, err = _run(base + [out_path])
        if rc == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 1024:
            return True
        # Some inputs have no audio stream at all: retry video-only.
        rc2, err2 = _run([
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", silent_video,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart", out_path,
        ])
        if rc2 == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 1024:
            return True
        if progress_cb:
            progress_cb(0.98, _tr("ffmpeg не смог перекодировать (%s); сохраняю mp4v", err.strip()[:120]))
    try:
        shutil.copyfile(silent_video, out_path)
        return True
    except Exception:
        return False


def _video_frames_and_fps(path: str) -> Tuple[int, float]:
    """Count frames and read FPS of a video file (0, 0.0 when unreadable)."""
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


def timestamp_name(prefix: str, ext: str) -> str:
    ext = ext if ext.startswith(".") else "." + ext
    return f"{prefix}_{time.strftime('%Y%m%d_%H%M%S')}{ext.lower()}"


def unique_path(directory: str, filename: str) -> str:
    """Avoid overwriting: add _1, _2, ... if the file already exists."""
    os.makedirs(directory, exist_ok=True)
    base, ext = os.path.splitext(filename)
    candidate = os.path.join(directory, filename)
    i = 1
    while os.path.exists(candidate):
        candidate = os.path.join(directory, f"{base}_{i}{ext}")
        i += 1
    return candidate


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------
@dataclass
class SwapResult:
    ok: bool
    output_path: str = ""
    faces_swapped: int = 0
    elapsed_s: float = 0.0
    message: str = ""
    frames: int = 0
    fps: float = 0.0
    providers: str = ""
    cancelled: bool = False
    meta: Dict[str, object] = field(default_factory=dict)


@dataclass
class SourceFace:
    """One detected face in a source image (for the UI face selector)."""
    index: int
    face: object          # insightface.app.common.Face
    bbox: Tuple[int, int, int, int]
    score: float
    area: int


class FaceSwapEngine:
    """Lazy-loading face swap engine.

    Parameters
    ----------
    det_size:
        Default detection size (640 for photo/video, 320 for webcam).
    det_thresh:
        Initial SCRFD threshold. When no face is found at the default 0.5 the
        engine retries with a lower threshold (0.2) so dim / small faces still
        work; set ``fallback_det_thresh=None`` to disable that.
    """

    def __init__(
        self,
        models_root: Optional[str] = None,
        swapper_path: Optional[str] = None,
        det_size: int = 640,
        det_thresh: float = 0.5,
        fallback_det_thresh: Optional[float] = 0.2,
        providers: Optional[Sequence[object]] = None,
        log: Optional[Callable[[str], None]] = None,
        blend_mode: str = "feather",
        color_match: bool = True,
        enhancer: bool = False,
    ) -> None:
        self.models_root = models_root or INSIGHTFACE_ROOT
        self.swapper_path = swapper_path or SWAPPER_PATH
        self._models_dir = MODELS_DIR
        self.det_size = int(det_size)
        self.det_thresh = float(det_thresh)
        self.fallback_det_thresh = fallback_det_thresh
        self.providers = list(providers) if providers else pick_providers()
        self.log = log or (lambda msg: None)
        # Blending: "feather" (default) | "multiband" | "legacy"
        self.blend_mode = blend_mode
        self.color_match = bool(color_match)
        self.use_enhancer = bool(enhancer)
        self._enhancer = None
        self._enhancer_failed = False
        self._app = None
        self._swapper = None
        self._current_det_size = None
        self._load_lock = threading.Lock()
        # Serializes ONNX Runtime calls across threads.  DirectML sessions
        # crash the process if two threads run inference concurrently (the
        # async webcam worker swaps while the main thread detects / runs
        # landmarks), so detection, swap and landmark calls share this
        # re-entrant lock (DLC uses the same global dml_lock approach).
        self._dml_lock = threading.RLock()

    # -- lifecycle ---------------------------------------------------------
    @property
    def app(self):
        self._ensure_loaded()
        return self._app

    @property
    def swapper(self):
        self._ensure_loaded()
        return self._swapper

    @property
    def provider_names(self) -> str:
        return provider_label(self.providers)

    def _ensure_loaded(self) -> None:
        if self._app is not None and self._swapper is not None:
            return
        with self._load_lock:
            if self._app is not None and self._swapper is not None:
                return
            self._load()

    def _resolve_models_dir(self) -> str:
        """Models dir used for buffalo_l / enhancer lookups.

        Explicit constructor overrides win; otherwise the directory that holds
        ``inswapper_128.onnx`` (or the env/default models dir) is used.
        """
        try:
            sw = os.path.dirname(os.path.abspath(self.swapper_path))
            if os.path.basename(os.path.abspath(self.swapper_path)).lower() == "inswapper_128.onnx":
                return sw
        except Exception:
            pass
        return MODELS_DIR

    def _buffalo_dir(self) -> Optional[str]:
        """Locate buffalo_l (flat ``models/buffalo_l`` or legacy insightface layout)."""
        cands = []
        # An explicit models_root (e.g. a temp dir) is checked first.
        try:
            root = os.path.abspath(self.models_root)
            cands += [
                os.path.join(root, "models", "buffalo_l"),
                os.path.join(root, "buffalo_l"),
                root,
            ]
        except Exception:
            pass
        cands += [
            os.path.join(self._resolve_models_dir(), "buffalo_l"),
            os.path.join(self._resolve_models_dir(), "insightface", "models", "buffalo_l"),
            BUFFALO_DIR,
        ]
        for cand in cands:
            if os.path.isfile(os.path.join(cand, "det_10g.onnx")):
                return cand
        return None

    def _load(self) -> None:
        import insightface
        from insightface.app import FaceAnalysis

        buffalo_dir = self._buffalo_dir()
        if not buffalo_dir:
            raise RuntimeError(
                _tr("Модели buffalo_l не найдены в %s. "
                    "Скачайте модели во вкладке «Установка» (или распакуйте "
                    "models/buffalo_l.zip в models/buffalo_l/).", MODELS_DIR)
            )
        if not os.path.isfile(self.swapper_path):
            raise RuntimeError(_tr("Модель inswapper не найдена: %s", self.swapper_path))

        t0 = time.time()
        self.log(_tr("Загрузка моделей (провайдеры: %s)…", self.provider_names))
        # Passing the absolute buffalo_l directory as `name` makes insightface
        # use it directly (no ~/.insightface lookup and no network download).
        self._app = FaceAnalysis(
            name=buffalo_dir,
            root=self.models_root,
            providers=self.providers,
            allowed_modules=["detection", "recognition"],
        )
        self._app.prepare(
            ctx_id=0,
            det_size=(self.det_size, self.det_size),
            det_thresh=self.det_thresh,
        )
        self._current_det_size = self.det_size
        self._swapper = insightface.model_zoo.get_model(
            self.swapper_path, providers=self.providers
        )
        self.log(
            _tr("Модели загружены за %.1f с (детектор: %s)",
                time.time() - t0,
                "%s, swap: %s" % (self._app.det_model.session.get_providers()[0],
                                  self._swapper.session.get_providers()[0]))
        )

    # -- detection helpers -------------------------------------------------
    def _prepare_det_size(self, det_size: Optional[int]) -> None:
        size = int(det_size or self.det_size)
        if size != self._current_det_size:
            self.app.prepare(
                ctx_id=0,
                det_size=(size, size),
                det_thresh=self.det_thresh,
            )
            self._current_det_size = size

    def _detect_faces(self, image_bgr: np.ndarray, with_embedding: bool = True) -> List[object]:
        """Detect faces; if none at det_thresh, retry at fallback_det_thresh."""
        app = self.app
        with self._dml_lock:
            old_th = getattr(app.det_model, "det_thresh", self.det_thresh)
            try:
                faces = app.get(image_bgr)
                if not faces and self.fallback_det_thresh is not None and \
                        old_th > self.fallback_det_thresh:
                    app.det_model.det_thresh = float(self.fallback_det_thresh)
                    faces = app.get(image_bgr)
                return faces
            finally:
                app.det_model.det_thresh = old_th

    # -- DLC-style look helpers -------------------------------------------
    @staticmethod
    def _look_needs_landmarks(look: Optional["LookOptions"]) -> bool:
        """True when the look needs 2d106 landmarks (forehead fade / mouth)."""
        if look is None:
            return False
        try:
            from dlc_look import look_needs_landmarks
            return bool(look_needs_landmarks(look))
        except Exception:
            return bool(getattr(look, "mouth_mask", False)) or \
                float(getattr(look, "forehead_height", 1.0) or 1.0) < 1.0

    def _ensure_look_landmarks(self, frame_bgr: np.ndarray, faces: List[object],
                               look: Optional["LookOptions"]) -> None:
        """Attach 2d106 landmarks in place when the look needs them."""
        if not faces or not self._look_needs_landmarks(look):
            return
        try:
            from dlc_look import ensure_landmarks
            with self._dml_lock:
                ensure_landmarks(self._app, frame_bgr, faces)
        except Exception as exc:  # optional feature: never break the swap
            self.log(_tr("Ландмарки 2d106: недоступны (%s); маска рта/лоб пропущены", exc))

    # -- DLC (real Deep-Live-Cam pipeline) helpers --------------------------
    def _dlc_bridge(self):
        """Import + configure the vendored Deep-Live-Cam bridge, sharing models.

        The engine's already-loaded InsightFace analyser and inswapper session
        are injected into the DLC modules so switching between the legacy and
        DLC paste-back never loads a second copy of the models.
        """
        import dlc_bridge

        dlc_bridge.configure(
            providers=self.providers,
            models_dir=self._resolve_models_dir(),
            det_size=self._current_det_size or self.det_size,
            log=self.log,
        )
        if self._app is not None and self._swapper is not None:
            try:
                dlc_bridge.share_resources(self._app, self._swapper)
            except Exception as exc:  # pragma: no cover - defensive
                self.log(_tr("DLC: не удалось переиспользовать модели (%s)", exc))
        return dlc_bridge

    def _dlc_use(self, look: Optional["LookOptions"]) -> bool:
        """True when this run should use the real DLC paste-back pipeline."""
        if look is None:
            return False
        try:
            import dlc_bridge
            return bool(dlc_bridge.is_dlc_look(look))
        except Exception:
            return False

    def _dlc_swap_frame(self, frame_bgr: np.ndarray, source_face, targets: List[object],
                        look: Optional["LookOptions"]) -> Tuple[np.ndarray, int]:
        """Swap ``targets`` with DLC's ``swap_face`` + paste-back pipeline."""
        bridge = self._dlc_bridge()
        bridge.apply_options(look, which="all" if len(targets) > 1 else "largest")
        try:
            import dlc.modules.globals as _g
            _g.enable_interpolation = False  # single photo: no previous frame
        except Exception:
            pass
        out = frame_bgr
        for f in targets:
            out = bridge.swap_faces(out, source_face, [f], look,
                                    enhancer=self.use_enhancer and not getattr(look, "enhance", False))
        return out, len(targets)

    def _dlc_enhance(self, frame_bgr: np.ndarray, faces: List[object]) -> np.ndarray:
        """GFPGAN enhancement through DLC's enhancer (same model/weights)."""
        try:
            bridge = self._dlc_bridge()
            return bridge.enhance_face(frame_bgr, faces)
        except Exception as exc:
            self.log(_tr("DLC-энхансер: пропуск (%s)", exc))
            return frame_bgr

    def _swap_look_face(self, out: np.ndarray, frame_bgr: np.ndarray,
                        source_face, target_face, look: Optional["LookOptions"],
                        original_frame: Optional[np.ndarray] = None,
                        pre_swapped: Optional[Tuple[np.ndarray, np.ndarray]] = None) -> np.ndarray:
        """Swap one face with the DLC-style look (or paste a cached result).

        The model call runs under ``_dml_lock`` (DirectML cannot run two
        inferences concurrently); the paste-back itself is CPU-only.
        """
        from dlc_look import LookOptions, paste_with_look, swap_with_look

        opts = look if isinstance(look, LookOptions) else LookOptions()
        if pre_swapped is not None:
            bgr_fake, M = pre_swapped
            return paste_with_look(out, bgr_fake, M, target_face, opts,
                                   original_frame=original_frame)
        with self._dml_lock:
            return swap_with_look(out, self.swapper, source_face, target_face, opts,
                                  original_frame=original_frame)

    def _detect_faces_only(self, image_bgr: np.ndarray) -> List[object]:
        """Detection-only path for video/webcam targets (no recognition)."""
        from insightface.app.common import Face
        app = self.app
        with self._dml_lock:
            old_th = getattr(app.det_model, "det_thresh", self.det_thresh)
            try:
                bboxes, kpss = app.det_model.detect(image_bgr, max_num=0)
                if bboxes.shape[0] == 0 and self.fallback_det_thresh is not None and \
                        old_th > self.fallback_det_thresh:
                    app.det_model.det_thresh = float(self.fallback_det_thresh)
                    bboxes, kpss = app.det_model.detect(image_bgr, max_num=0)
                faces = []
                for i in range(bboxes.shape[0]):
                    faces.append(
                        Face(
                            bbox=bboxes[i, 0:4],
                            kps=kpss[i] if kpss is not None else None,
                            det_score=bboxes[i, 4],
                        )
                    )
                return faces
            finally:
                app.det_model.det_thresh = old_th

    @staticmethod
    def _pick_faces(faces: List[object], which: str) -> List[object]:
        if not faces:
            return []
        if which == "all":
            return list(faces)
        # "largest" (default)
        return [max(faces, key=lambda f: (f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1]))]

    # -- source faces ------------------------------------------------------
    def detect_source_faces(self, source_path: str) -> Tuple[np.ndarray, List[SourceFace]]:
        """Load source image and detect all faces (for UI + engine).

        Source detection always runs at 640 px: faces on a source photo are
        usually the only thing that matters, and 320 can miss them. The
        previous target det_size is restored afterwards.
        """
        img = imread_unicode(source_path)
        if img is None:
            raise RuntimeError(_tr("Не удалось прочитать изображение: %s", source_path))
        prev_size = self._current_det_size
        self._prepare_det_size(max(640, int(self.det_size or 640)))
        try:
            faces = self._detect_faces(img, with_embedding=True)
        finally:
            if prev_size is not None and prev_size != self._current_det_size:
                self._prepare_det_size(prev_size)
        result: List[SourceFace] = []
        for i, f in enumerate(sorted(faces, key=lambda f: (
                -((f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1]))))):
            x1, y1, x2, y2 = [int(v) for v in f.bbox]
            result.append(
                SourceFace(
                    index=i,
                    face=f,
                    bbox=(x1, y1, x2, y2),
                    score=float(f.det_score),
                    area=max(1, (x2 - x1) * (y2 - y1)),
                )
            )
        return img, result

    def source_face(self, source_path: str, face_index: int = 0,
                    det_size: Optional[int] = None) -> SourceFace:
        """Return one source face (index into size-sorted detections)."""
        self._prepare_det_size(det_size or self.det_size)
        _, faces = self.detect_source_faces(source_path)
        if not faces:
            raise RuntimeError(
                _tr("На фото-источнике не найдено лицо. Выберите другое фото, "
                "где лицо крупнее и лучше освещено.")
            )
        idx = max(0, min(int(face_index), len(faces) - 1))
        return faces[idx]

    # -- core swap ---------------------------------------------------------
    def _enhance(self, frame: np.ndarray, faces: List[object]) -> np.ndarray:
        """Optionally restore/enhance the swapped faces (GFPGAN-1024)."""
        if not self.use_enhancer or self._enhancer_failed or not faces:
            return frame
        if self._enhancer is None:
            try:
                from blending import FaceEnhancer, enhancer_model_path
                path = enhancer_model_path(self._resolve_models_dir())
                if not os.path.isfile(path):
                    raise RuntimeError(
                        _tr("gfpgan-1024.onnx не найден (%s). Скачайте его или "
                        "отключите энхансер.", path)
                    )
                self.log(_tr("Загрузка GFPGAN-1024 (энхансер лица)…"))
                self._enhancer = FaceEnhancer(path, providers=self.providers, log=self.log)
                self.log(_tr("GFPGAN загружен (%s)", self._enhancer.providers[0]))
            except Exception as exc:
                self._enhancer_failed = True
                self.log(_tr("Энхансер недоступен: %s", exc))
                return frame
        try:
            return self._enhancer.enhance_frame(frame, faces)
        except Exception as exc:
            self.log(_tr("Энхансер: ошибка (%s), кадр без улучшения", exc))
            return frame

    def _swap_frame(self, frame_bgr: np.ndarray, source_face, which: str,
                    detect_only: bool = False,
                    look: Optional["LookOptions"] = None) -> Tuple[np.ndarray, int]:
        """Swap faces and paste them back with the selected blending mode.

        ``look`` (optional ``dlc_look.LookOptions``) switches to the
        DLC-equivalent pipeline (soft elliptical mask, forehead/mouth masks,
        Poisson, opacity, sharpness, enhancer, colour match).  ``None`` keeps
        the original behaviour byte-for-byte.
        """
        if detect_only:
            faces = self._detect_faces_only(frame_bgr)
        else:
            faces = self._detect_faces(frame_bgr, with_embedding=False)
        targets = self._pick_faces(faces, which)
        out = frame_bgr
        if look is not None and self._dlc_use(look):
            # Real Deep-Live-Cam pipeline (default "DLC" mask mode).
            return self._dlc_swap_frame(frame_bgr, source_face, targets, look)
        if look is not None:
            self._ensure_look_landmarks(frame_bgr, targets, look)
            original = frame_bgr.copy() if len(targets) > 1 else frame_bgr
            for f in targets:
                out = self._swap_look_face(out, frame_bgr, source_face, f, look,
                                           original_frame=original)
            # The look pipeline handles the optional GFPGAN enhancer itself;
            # legacy self.use_enhancer is still honoured for look runs.
            if self.use_enhancer and not getattr(look, "enhance", False):
                out = self._enhance(out, targets)
            return out, len(targets)
        if self.blend_mode == "legacy":
            for f in targets:
                out = self.swapper.get(out, f, source_face, paste_back=True)
        else:
            from blending import swap_paste
            for f in targets:
                bgr_fake, M = self.swapper.get(out, f, source_face, paste_back=False)
                out = swap_paste(out, bgr_fake, M, f, mode=self.blend_mode,
                                 color_match=self.color_match)
        out = self._enhance(out, targets)
        return out, len(targets)

    # -- photo -------------------------------------------------------------
    def swap_image(
        self,
        src_img_path: str,
        target_path: str,
        out_path: str,
        which: str = "largest",
        det_size: int = 640,
        face_index: int = 0,
        progress_cb: Optional[Callable[[float, str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        look: Optional["LookOptions"] = None,
    ) -> SwapResult:
        """Swap one face from ``src_img_path`` onto the target photo.

        ``look`` is an optional ``dlc_look.LookOptions``; ``None`` keeps the
        original engine behaviour unchanged.
        """
        t0 = time.time()
        res = SwapResult(ok=False, output_path=out_path, providers=self.provider_names)
        try:
            if progress_cb:
                progress_cb(0.05, _tr("Загрузка фото-источника…"))
            self._prepare_det_size(det_size)
            src_img, faces = self.detect_source_faces(src_img_path)
            if not faces:
                raise RuntimeError(
                    _tr("На фото-источнике не найдено лицо. Попробуйте другое фото "
                    "(лицо крупнее, анфас, хороший свет).")
                )
            idx = max(0, min(int(face_index), len(faces) - 1))
            source_face = faces[idx].face

            if cancel_event is not None and cancel_event.is_set():
                res.cancelled = True
                res.message = _tr("Отменено")
                return res

            if progress_cb:
                progress_cb(0.25, _tr("Загрузка целевого фото…"))
            target = imread_unicode(target_path)
            if target is None:
                raise RuntimeError(_tr("Не удалось прочитать целевое изображение: %s", target_path))

            if progress_cb:
                progress_cb(0.45, _tr("Поиск лиц и замена…"))
            if self._dlc_use(look):
                # Real Deep-Live-Cam pipeline: DLC swap + paste-back (+ GFPGAN).
                bridge = self._dlc_bridge()
                try:
                    n = bridge.swap_photo(
                        src_img_path, target_path, out_path, which=which,
                        det_size=det_size, face_index=face_index, look=look,
                        enhancer=bool(self.use_enhancer),
                        providers=self.providers,
                        models_dir=self._resolve_models_dir(),
                        progress_cb=progress_cb,
                        log=self.log,
                        source_face=source_face,
                        app=self._app, swapper=self._swapper,
                    )
                except Exception as exc:
                    self.log(_tr("DLC-пайплайн фото: ошибка (%s); повтор через legacy", exc))
                    n = 0
                if n > 0 and os.path.isfile(out_path):
                    res.ok = True
                    res.faces_swapped = n
                    res.elapsed_s = time.time() - t0
                    res.message = _tr("Готово: заменено лиц — %d, %.1f с", n, res.elapsed_s)
                    if progress_cb:
                        progress_cb(1.0, res.message)
                    self.log(
                        _tr("Фото (DLC): %s -> %s; лиц: %d; %.2f с; %s",
                        os.path.basename(src_img_path), os.path.basename(target_path),
                        n, res.elapsed_s, self.provider_names)
                    )
                    return res
                # DLC path failed: fall back to the legacy in-house blend so the
                # user still gets a result instead of an error.
                look = None
            out, n = self._swap_frame(target, source_face, which, detect_only=False,
                                      look=look)
            if n == 0:
                raise RuntimeError(
                    _tr("На целевом фото не найдено лицо. Попробуйте другое фото "
                    "или режим «Качественнее (640)».")
                )

            if progress_cb:
                progress_cb(0.85, _tr("Сохранение результата…"))
            if not imwrite_unicode(out_path, out):
                raise RuntimeError(_tr("Не удалось сохранить результат: %s", out_path))
            res.ok = True
            res.faces_swapped = n
            res.elapsed_s = time.time() - t0
            res.message = _tr("Готово: заменено лиц — %d, %.1f с", n, res.elapsed_s)
            if progress_cb:
                progress_cb(1.0, res.message)
            self.log(
                _tr("Фото: %s -> %s; лиц: %d; %.2f с; %s",
                os.path.basename(src_img_path), os.path.basename(target_path),
                n, res.elapsed_s, self.provider_names)
            )
            return res
        except Exception as exc:
            res.message = _tr("Ошибка: %s", exc)
            res.elapsed_s = time.time() - t0
            self.log(res.message)
            return res

    # -- video -------------------------------------------------------------
    def _video_info(self, path: str) -> Dict[str, float]:
        cap = cv2.VideoCapture(path)
        info = {"fps": 0.0, "frames": 0, "width": 0, "height": 0, "duration": 0.0}
        if cap.isOpened():
            fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
            frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
            w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
            h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
            info.update(
                fps=fps,
                frames=frames,
                width=w,
                height=h,
                duration=(frames / fps) if fps > 0 and frames > 0 else 0.0,
            )
        cap.release()
        return info

    def swap_video(
        self,
        src_img_path: str,
        target_video: str,
        out_video: str,
        which: str = "largest",
        det_size: int = 640,
        detect_every: int = 1,
        face_index: int = 0,
        progress_cb: Optional[Callable[[float, str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        look: Optional["LookOptions"] = None,
    ) -> SwapResult:
        """Swap faces in ``target_video`` (audio preserved via ffmpeg).

        ``look`` is an optional ``dlc_look.LookOptions``; ``None`` keeps the
        original engine behaviour unchanged.  With ``look.interpolation`` the
        previous output frame is blended into the current one (DLC-style
        temporal smoothing) and the detection cadence is honoured.
        """
        t0 = time.time()
        res = SwapResult(ok=False, output_path=out_video, providers=self.provider_names)
        silent_path = out_video + ".silent.mp4"
        try:
            if progress_cb:
                progress_cb(0.02, _tr("Загрузка фото-источника…"))
            self._prepare_det_size(det_size)
            _, faces = self.detect_source_faces(src_img_path)
            if not faces:
                raise RuntimeError(
                    _tr("На фото-источнике не найдено лицо. Попробуйте другое фото.")
                )
            source_face = faces[max(0, min(int(face_index), len(faces) - 1))].face

            if self._dlc_use(look):
                # Real Deep-Live-Cam pipeline (FFmpeg pipes + DLC per-frame
                # processing incl. interpolation/sharpness, audio mux).
                bridge = self._dlc_bridge()
                work = os.path.join(LOGS_DIR, "dlc_work")
                try:
                    ok_dlc, n_frames = bridge.swap_video(
                        src_img_path, target_video, out_video, which=which,
                        det_size=det_size, face_index=face_index, look=look,
                        enhancer=bool(self.use_enhancer),
                        providers=self.providers,
                        models_dir=self._resolve_models_dir(),
                        progress_cb=progress_cb,
                        cancel_event=cancel_event,
                        temp_root=work,
                        log=self.log,
                        source_face=source_face,
                        app=self._app, swapper=self._swapper,
                    )
                except Exception as exc:
                    if type(exc).__name__ == "Cancelled":
                        res.cancelled = True
                        res.message = _tr("Отменено")
                        res.elapsed_s = time.time() - t0
                        return res
                    self.log(_tr("DLC-пайплайн видео: ошибка (%s); повтор через legacy", exc))
                    ok_dlc, n_frames = False, 0
                if ok_dlc and os.path.isfile(out_video):
                    res.ok = True
                    res.frames = int(n_frames)
                    res.faces_swapped = int(n_frames)
                    res.elapsed_s = time.time() - t0
                    res.fps = n_frames / max(res.elapsed_s, 1e-6)
                    res.message = (
                        f"Готово: {n_frames} кадров за {res.elapsed_s:.1f} с "
                        f"({res.fps:.1f} fps)"
                    )
                    if progress_cb:
                        progress_cb(1.0, res.message)
                    self.log(
                        _tr("Видео (DLC): %s; кадров %d; %.1f с; %.1f fps; %s",
                        os.path.basename(target_video), n_frames, res.elapsed_s,
                        res.fps, self.provider_names)
                    )
                    return res
                # DLC pipeline failed → legacy in-house implementation below.
                look = None

            cap = cv2.VideoCapture(target_video)
            if not cap.isOpened():
                raise RuntimeError(_tr("Не удалось открыть видео: %s", target_video))
            fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0) or 30.0
            width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
            height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
            total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
            if width <= 0 or height <= 0:
                ok0, f0 = cap.read()
                if not ok0:
                    raise RuntimeError(_tr("Видео не содержит кадров"))
                height, width = f0.shape[:2]
                cap.set(cv2.CAP_PROP_POS_FRAMES, 0)

            fourcc = cv2.VideoWriter_fourcc(*"mp4v")
            writer = cv2.VideoWriter(silent_path, fourcc, fps, (width, height))
            if not writer.isOpened():
                # Try MJPG/AVI fallback if mp4v is unavailable
                silent_path = out_video + ".silent.avi"
                writer = cv2.VideoWriter(
                    silent_path, cv2.VideoWriter_fourcc(*"MJPG"), fps, (width, height)
                )
            if not writer.isOpened():
                raise RuntimeError(_tr("Не удалось открыть видеокодер (VideoWriter)"))

            detect_every = max(1, int(detect_every))
            n_done = 0
            n_swapped = 0
            last_targets: List[object] = []
            frame_idx = 0
            last_progress = time.time()
            prev_out: Optional[np.ndarray] = None
            look_opts = None
            if look is not None:
                from dlc_look import LookOptions, look_needs_landmarks
                look_opts = look if isinstance(look, LookOptions) else LookOptions()
                look_landmarks = bool(look_needs_landmarks(look_opts))
            else:
                look_landmarks = False
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    res.cancelled = True
                    break
                ok, frame = cap.read()
                if not ok:
                    break
                if frame_idx % detect_every == 0:
                    det_faces = self._detect_faces_only(frame)
                    if look_landmarks:
                        # Attach 2d106 landmarks at detection time only (the
                        # fast detector itself does not run them).
                        self._ensure_look_landmarks(frame, det_faces, look_opts)
                    last_targets = self._pick_faces(det_faces, which)
                out = frame
                if last_targets:
                    if look_opts is not None:
                        original = frame.copy() if len(last_targets) > 1 else frame
                        for f in last_targets:
                            out = self._swap_look_face(out, frame, source_face, f,
                                                       look_opts, original_frame=original)
                        if self.use_enhancer and not getattr(look_opts, "enhance", False):
                            out = self._enhance(out, last_targets)
                    elif self.blend_mode == "legacy":
                        for f in last_targets:
                            out = self.swapper.get(out, f, source_face, paste_back=True)
                    else:
                        from blending import swap_paste
                        for f in last_targets:
                            bgr_fake, M = self.swapper.get(
                                out, f, source_face, paste_back=False
                            )
                            out = swap_paste(out, bgr_fake, M, f,
                                             mode=self.blend_mode,
                                             color_match=self.color_match)
                    if look_opts is None:
                        out = self._enhance(out, last_targets)
                if look_opts is not None:
                    from dlc_look import temporal_blend
                    if look_opts.interpolation and last_targets:
                        out = temporal_blend(prev_out, out,
                                             look_opts.interpolation_weight)
                        prev_out = out
                    elif not look_opts.interpolation:
                        prev_out = None
                    else:
                        # Face temporarily lost: keep the state, no blend.
                        pass
                if last_targets:
                    n_swapped += 1
                writer.write(out)
                n_done += 1
                frame_idx += 1
                if progress_cb and (time.time() - last_progress > 0.35 or (total and n_done >= total)):
                    last_progress = time.time()
                    frac = (n_done / total) if total > 0 else 0.0
                    progress_cb(
                        min(0.95, 0.03 + 0.92 * frac),
                        _tr("Обработка видео: кадр %s/%s (%.1f fps)",
                        n_done, total or "?", n_done / max(time.time() - t0, 1e-6)),
                    )
            cap.release()
            writer.release()

            if res.cancelled:
                res.message = _tr("Отменено")
                res.elapsed_s = time.time() - t0
                return res
            if n_done == 0:
                raise RuntimeError(_tr("Не удалось прочитать ни одного кадра видео"))
            if n_swapped == 0:
                raise RuntimeError(
                    _tr("В видео не найдено лиц. Проверьте видео или режим детекции.")
                )

            okmux = mux_video(silent_path, target_video, out_video, progress_cb)
            if not okmux or not os.path.isfile(out_video):
                raise RuntimeError(_tr("Не удалось сохранить итоговое видео"))

            res.ok = True
            res.frames = n_done
            res.faces_swapped = n_swapped
            res.elapsed_s = time.time() - t0
            res.fps = n_done / max(res.elapsed_s, 1e-6)
            res.message = (
                f"Готово: {n_done} кадров за {res.elapsed_s:.1f} с "
                f"({res.fps:.1f} fps)"
            )
            if progress_cb:
                progress_cb(1.0, res.message)
            self.log(
                _tr("Видео: %s; кадров %d; %.1f с; %.1f fps; детекция каждые %d; %s",
                os.path.basename(target_video), n_done, res.elapsed_s, res.fps,
                detect_every, self.provider_names)
            )
            return res
        except Exception as exc:
            res.message = _tr("Ошибка: %s", exc)
            res.elapsed_s = time.time() - t0
            self.log(res.message)
            return res
        finally:
            if os.path.isfile(silent_path):
                try:
                    os.remove(silent_path)
                except OSError:
                    pass

    # -- webcam helper (camera list) ---------------------------------------
    @staticmethod
    def list_cameras(max_index: int = 5) -> List[int]:
        """Probe camera indices; returns those that open (may be empty)."""
        found: List[int] = []
        backend = camera_backend()
        for idx in range(max_index):
            cap = None
            try:
                cap = cv2.VideoCapture(idx, backend) if backend else cv2.VideoCapture(idx)
                if cap is not None and cap.isOpened():
                    ok, frame = cap.read()
                    if ok and frame is not None and frame.size > 0:
                        found.append(idx)
            except Exception:
                pass
            finally:
                if cap is not None:
                    cap.release()
        return found


# ---------------------------------------------------------------------------
# Webcam (experimental)
# ---------------------------------------------------------------------------
def run_webcam(
    engine: FaceSwapEngine,
    source_path: str,
    camera_index: int = 0,
    which: str = "largest",
    det_size: int = 320,
    face_index: int = 0,
    window_name: str = "VirtualLive · Замена лиц — камера (q / ESC — выход)",
    stop_event: Optional[threading.Event] = None,
    status_cb: Optional[Callable[[str], None]] = None,
    async_swap: bool = True,
    show_fps: bool = True,
    frame_cb: Optional[Callable[[np.ndarray, float], None]] = None,
    look: Optional["LookOptions"] = None,
) -> SwapResult:
    """Live webcam preview with swap.

    The swap model runs in a background thread (only the newest frame is kept),
    while the preview runs at detection speed. On a small (4 GB) GPU the face
    itself refreshes only as fast as inswapper runs (~2-4 fps), so movement
    looks delayed — this is expected and reported in the docs.

    ``look`` (optional ``dlc_look.LookOptions``) enables the DLC-equivalent
    look (soft mask, forehead/mouth masks, Poisson, opacity, sharpness,
    enhancer, temporal interpolation).  ``None`` keeps the original behaviour.
    In the async path a cached swap result is pasted with the *current*
    frame's alignment and the DLC look; temporal interpolation (if enabled)
    blends consecutive output frames.

    Press q or ESC in the preview window to stop. Returns a SwapResult.
    """
    t0 = time.time()
    res = SwapResult(ok=False, providers=engine.provider_names)
    cap = None
    try:
        status = status_cb or (lambda msg: None)
        look_opts = None
        if look is not None:
            from dlc_look import LookOptions, look_needs_landmarks
            look_opts = look if isinstance(look, LookOptions) else LookOptions()
            look_landmarks = bool(look_needs_landmarks(look_opts))
        else:
            look_landmarks = False
        status(_tr("Подготовка камеры…"))
        engine._prepare_det_size(det_size)
        _, faces = engine.detect_source_faces(source_path)
        if not faces:
            raise RuntimeError(
                _tr("На фото-источнике не найдено лицо. Загрузите другое фото "
                    "(анфас, лицо крупнее, хороший свет).")
            )
        source_face = faces[max(0, min(int(face_index), len(faces) - 1))].face

        backend = camera_backend()
        cap = cv2.VideoCapture(camera_index, backend) if backend else cv2.VideoCapture(camera_index)
        if cap is None or not cap.isOpened():
            # Retry with the OpenCV default backend (0 = auto).
            cap = cv2.VideoCapture(camera_index)
        if cap is None or not cap.isOpened():
            raise RuntimeError(
                _tr("Камера %d не найдена или занята другим приложением. "
                "Подключите камеру и попробуйте снова.", camera_index)
            )
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
        cap.set(cv2.CAP_PROP_FPS, 30)
        try:
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        except Exception:
            pass

        stop = stop_event or threading.Event()
        win = window_name
        use_cv_window = frame_cb is None
        if use_cv_window:
            try:
                cv2.namedWindow(win, cv2.WINDOW_NORMAL)
                cv2.resizeWindow(win, 800, 600)
            except Exception:
                pass

        # --- real Deep-Live-Cam live pipeline (default "DLC" mask mode) -----
        dlc_bridge = None
        dlc_async = None
        dlc_supported = bool(look_opts is not None and engine._dlc_use(look_opts))
        if dlc_supported:
            try:
                dlc_bridge = engine._dlc_bridge()
                dlc_supported = bool(engine._dlc_use(look_opts))
                if dlc_supported:
                    # DLC live path: sharpness + temporal interpolation are
                    # applied by post_process() (DLC apply_post_processing).
                    dlc_bridge.apply_options(look_opts, which=which)
                if dlc_supported and async_swap:
                    dlc_async = dlc_bridge.create_async_swapper()
                    # Warm the model before the loop starts so the first
                    # frames are swapped instead of flashing the raw face.
                    try:
                        engine.swapper  # ensure loaded
                        dlc_bridge.configure(
                            providers=engine.providers,
                            models_dir=engine._resolve_models_dir(),
                            det_size=det_size, log=engine.log,
                        )
                        dlc_bridge.share_resources(engine._app, engine._swapper)
                    except Exception:
                        pass
                dlc_bridge.reset_live_state()
            except Exception as exc:
                engine.log(_tr("DLC live: недоступен (%s); legacy-режим", exc))
                dlc_supported = False
                dlc_async = None

        # Async swap worker (latest frame only)
        latest_lock = threading.Lock()
        latest = {"job": None, "result": None, "generation": 0}
        stop_worker = threading.Event()

        def worker():
            while not stop_worker.is_set():
                with latest_lock:
                    job = latest["job"]
                    latest["job"] = None
                if job is None:
                    time.sleep(0.005)
                    continue
                frame, target_face = job
                try:
                    with engine._dml_lock:
                        bgr_fake, M = engine.swapper.get(
                            frame, target_face, source_face, paste_back=False
                        )
                    with latest_lock:
                        # Publish the newest completed swap (the main loop only
                        # keeps the latest job and pastes with the current
                        # frame alignment; see the DLC-look / feather paths).
                        latest["result"] = (bgr_fake, M, target_face)
                except Exception:
                    pass

        if async_swap and dlc_async is None:
            worker_thread = threading.Thread(
                target=worker, name="faceswap-webcam-worker", daemon=True
            )
            worker_thread.start()

        frames = 0
        last_face = None
        last_face_time = 0.0
        fps = 0.0
        t_prev = time.time()
        frames_since_detect = 0
        detect_interval = 2
        prev_out: Optional[np.ndarray] = None
        status(_tr("Камера запущена. q или ESC — выход."))

        while True:
            if stop.is_set():
                break
            ok, frame = cap.read()
            if not ok or frame is None:
                break
            frame = cv2.flip(frame, 1)
            now = time.time()
            # Detect every N frames; reuse last target face in between.
            if last_face is None or frames_since_detect >= detect_interval:
                if dlc_supported and dlc_bridge is not None:
                    detected = dlc_bridge.detect_live(
                        frame, which=which, landmarks=bool(look_landmarks)
                    )
                    last_face = detected[0] if detected else None
                else:
                    detected = engine._pick_faces(
                        engine._detect_faces_only(frame), which
                    )
                    if look_landmarks:
                        engine._ensure_look_landmarks(frame, detected, look_opts)
                    last_face = detected[0] if detected else None
                last_face_time = now
                frames_since_detect = 0
            frames_since_detect += 1

            out = frame
            did_swap = False
            if last_face is not None:
                if dlc_supported and dlc_bridge is not None:
                    # Deep-Live-Cam's own live path: AsyncLiveSwapper (or sync
                    # swap_face) + paste_swapped_face + post-processing.
                    try:
                        if dlc_async is not None:
                            out, swapped_now = dlc_bridge.async_live_swap(
                                source_face, last_face, frame, dlc_async
                            )
                        else:
                            out, swapped_now = dlc_bridge.live_swap(
                                source_face, last_face, frame
                            )
                        if swapped_now:
                            did_swap = True
                            res.faces_swapped += 1
                        if (float(getattr(look_opts, "sharpness", 0.0) or 0.0) > 0.0
                                or bool(getattr(look_opts, "interpolation", False))):
                            out = dlc_bridge.post_process(out, [last_face])
                        if engine.use_enhancer:
                            out = dlc_bridge.enhance_live(out, [last_face])
                    except Exception as exc:
                        engine.log(_tr("DLC live: кадр без замены (%s)", exc))
                        out = frame
                elif async_swap:
                    with latest_lock:
                        latest["job"] = (frame.copy(), last_face)
                        latest["generation"] += 1
                        result = latest["result"]
                    if result is not None:
                        bgr_fake, M, result_face = result
                        if look_opts is not None:
                            try:
                                from dlc_look import (
                                    alignment_for, is_same_target, paste_with_look,
                                )
                                # Paste the (older) inference result with the
                                # *current* face alignment so it follows motion.
                                if is_same_target(result_face, last_face):
                                    M_cur = alignment_for(frame, last_face, bgr_fake.shape[0])
                                    if M_cur is None:
                                        M_cur = M
                                    out = paste_with_look(
                                        frame, bgr_fake, M_cur, last_face, look_opts
                                    )
                                    did_swap = True
                            except Exception:
                                out = frame
                        else:
                            try:
                                from blending import swap_paste as _swap_paste
                                same = True
                                try:
                                    from dlc_look import is_same_target
                                    same = is_same_target(result_face, last_face)
                                except Exception:
                                    same = True
                                if same:
                                    out = _swap_paste(
                                        frame, bgr_fake, M, last_face,
                                        mode="feather", color_match=engine.color_match,
                                    )
                                    did_swap = True
                            except Exception:
                                out = frame
                else:
                    try:
                        if look_opts is not None:
                            out, _ = engine._swap_frame(
                                frame, source_face, which, detect_only=True,
                                look=look_opts,
                            )
                        else:
                            out, _ = engine._swap_frame(
                                frame, source_face, which, detect_only=True
                            )
                        did_swap = True if _ else False
                    except Exception:
                        out = frame
            if look_opts is not None and not dlc_supported:
                from dlc_look import temporal_blend
                if look_opts.interpolation and did_swap:
                    out = temporal_blend(prev_out, out, look_opts.interpolation_weight)
                    prev_out = out
                elif last_face is None:
                    prev_out = None
            dt = now - t_prev
            t_prev = now
            if dt > 0:
                fps = 0.9 * fps + 0.1 * (1.0 / dt)
            if show_fps:
                cv2.putText(
                    out, f"{fps:.1f} fps | q/ESC - exit", (10, 28),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.7, (80, 255, 120), 2, cv2.LINE_AA,
                )
            if frame_cb is not None:
                try:
                    frame_cb(out, fps)
                except Exception:
                    pass
                frames += 1
                continue
            try:
                cv2.imshow(win, out)
                key = cv2.waitKey(1) & 0xFF
            except Exception:
                key = 27
            if key in (ord("q"), ord("Q"), 27):
                break
            frames += 1

        stop_worker.set()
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
        res.message = (
            _tr("Камера остановлена: %d кадров, %.1f с, %.1f fps, свапов: %d",
                frames, res.elapsed_s, res.fps, res.faces_swapped)
            if res.ok else _tr("Камера не отдала ни одного кадра")
        )
        return res
    except Exception as exc:
        res.message = _tr("Ошибка камеры: %s", exc)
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
            if frame_cb is None:
                cv2.destroyWindow(window_name)
                cv2.waitKey(1)
        except Exception:
            pass


def run_webcam_blocking(
    engine: FaceSwapEngine,
    source_path: str,
    camera_index: int = 0,
    which: str = "largest",
    det_size: int = 320,
    face_index: int = 0,
    stop_event: Optional[threading.Event] = None,
    look: Optional["LookOptions"] = None,
) -> SwapResult:
    """Convenience wrapper for scripts/tests (same as run_webcam)."""
    return run_webcam(
        engine, source_path, camera_index=camera_index, which=which,
        det_size=det_size, face_index=face_index, stop_event=stop_event,
        look=look,
    )


__all__ = [
    "FaceSwapEngine", "SwapResult", "SourceFace", "run_webcam",
    "run_webcam_blocking", "imread_unicode", "imwrite_unicode",
    "pick_providers", "available_providers", "find_ffmpeg",
    "timestamp_name", "unique_path", "BASE_DIR", "MODELS_DIR",
    "INSIGHTFACE_ROOT", "SWAPPER_PATH", "OUTPUTS_DIR", "SAMPLES_DIR",
    "IMAGE_EXTS", "VIDEO_EXTS", "platform_name", "camera_backend",
    "provider_order", "resolve_buffalo_dir", "no_window_flags",
]
