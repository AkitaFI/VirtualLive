"""Shared path constants for the vendored Deep-Live-Cam modules.

Local modification (VirtualLive): models live in ``faceswap/models`` (the
directory that already holds ``inswapper_128.onnx``, ``buffalo_l/`` and
``gfpgan-1024.onnx``), and can be overridden with the same environment
variables the legacy engine uses (``VL_FS_MODELS`` / ``FS_MODELS``).
"""

import os
import shutil

# .../faceswap/dlc/modules/paths.py -> faceswap
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _default_models_dir() -> str:
    env = (os.environ.get("VL_FS_MODELS") or os.environ.get("FS_MODELS") or "").strip()
    if env:
        return os.path.abspath(os.path.expanduser(env))
    return os.path.join(ROOT_DIR, "models")


MODELS_DIR = _default_models_dir()

# Optional scratch directory for the disk-based video helpers.  When empty the
# upstream behaviour (a ``temp/`` folder next to the target video) is kept;
# VirtualLive sets this to its own work/logs directory so a user's media folder
# is never polluted.
TEMP_ROOT = os.environ.get("VL_DLC_TEMP_ROOT") or ""


def set_models_dir(path: str) -> str:
    """Override the models directory at runtime (used by the bridge/service)."""
    global MODELS_DIR
    MODELS_DIR = os.path.abspath(path)
    return MODELS_DIR


def set_temp_root(path: str) -> str:
    """Override the scratch directory (empty string = upstream behaviour)."""
    global TEMP_ROOT
    TEMP_ROOT = os.path.abspath(path) if path else ""
    return TEMP_ROOT


def ffmpeg_exe() -> str:
    """Locate an ffmpeg binary.

    VirtualLive ships ffmpeg through ``imageio-ffmpeg`` (no system ffmpeg and
    no ffprobe on Windows/macOS installs).  Falls back to PATH for Colab/Linux.
    """
    try:
        import imageio_ffmpeg

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and os.path.isfile(exe):
            return exe
    except Exception:
        pass
    return shutil.which("ffmpeg") or "ffmpeg"


def ffprobe_exe():
    """ffprobe is not bundled with VirtualLive; return None unless present."""
    return shutil.which("ffprobe")
