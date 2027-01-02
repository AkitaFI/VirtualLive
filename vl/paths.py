# -*- coding: utf-8 -*-
"""VirtualLive filesystem layout (development checkout and installed builds).

Both the dev checkout (repository root) and every installed build use the same
layout: the directory that contains ``app.py`` is the application root.  The
installer / install script places the application in a writable per-user
location, so runtime data (voices, accounts, models, logs, cache) lives inside
the application root as well.

Overridable through environment variables (used by tests and advanced users):

    VL_ROOT          application root (default: parent of the ``vl`` package)
    VL_VOICES_DIR    voice library (default: <root>/voice/voices)
    VL_ACCOUNTS_DIR  Colab account profiles (default: <root>/voice/accounts)
    VL_FS_MODELS     face-swap models dir (default: <root>/faceswap/models)
    VL_MODELS_DIR    shared RVC base models (default: <root>/cloud-pack/voice)
    VL_CACHE_DIR     downloads cache (default: <root>/cache)
"""
from __future__ import annotations

import os
import sys

APP_NAME = "VirtualLive"
APP_VERSION = "1.3.1"
APP_ID = "VirtualLive"
APP_URL = "https://github.com/AkitaFI/VirtualLive"
# Links used by the in-app About card (bug report / security / privacy).
ISSUES_URL = APP_URL + "/issues/new/choose"
SECURITY_URL = APP_URL + "/blob/main/SECURITY.md"
PRIVACY_URL = APP_URL + "/blob/main/PRIVACY.md"
NOTICE_URL = APP_URL + "/blob/main/NOTICE.md"

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _env_path(name: str, default: str) -> str:
    val = (os.environ.get(name) or "").strip()
    return os.path.abspath(os.path.expanduser(val)) if val else default


ROOT = _env_path("VL_ROOT", _ROOT)
VOICE_DIR = os.path.join(ROOT, "voice")
FACE_DIR = os.path.join(ROOT, "faceswap")
ASSETS_DIR = os.path.join(ROOT, "assets")
CLOUD_PACK = os.path.join(ROOT, "cloud-pack")
BASE_MODELS_DIR = _env_path("VL_MODELS_DIR", os.path.join(CLOUD_PACK, "voice"))
VOICES_DIR = _env_path("VL_VOICES_DIR", os.path.join(VOICE_DIR, "voices"))
ACCOUNTS_DIR = _env_path("VL_ACCOUNTS_DIR", os.path.join(VOICE_DIR, "accounts"))
FS_MODELS_DIR = _env_path("VL_FS_MODELS", os.path.join(FACE_DIR, "models"))
CACHE_DIR = _env_path("VL_CACHE_DIR", os.path.join(ROOT, "cache"))
RUNTIME_DIR = os.path.join(ROOT, "runtime")
LOGS_DIR = os.path.join(ROOT, "logs")

# Base RVC model files required by the engine (also part of base-models pack).
BASE_MODEL_FILES = ("contentvec.onnx", "rmvpe.onnx", "mel_basis.npy")

# Face-swap model files (mirrors fs_bootstrap.py / colab_backend.py).
FS_MODEL_FILES = ("inswapper_128.onnx", "gfpgan-1024.onnx", "buffalo_l.zip")


def runtime_python() -> str:
    """Interpreter of the bundled runtime, or the current interpreter in dev."""
    exe = os.path.join(RUNTIME_DIR, "python", "python.exe")
    if os.path.isfile(exe):
        return exe
    exe = os.path.join(RUNTIME_DIR, "python", "bin", "python3")
    if os.path.isfile(exe):
        return exe
    # Development checkout on the original machine: legacy pycolab interpreter.
    legacy = os.path.join(VOICE_DIR, "pycolab", "Scripts", "python.exe")
    if os.path.isfile(legacy):
        return legacy
    return sys.executable


def runtime_has_bundled() -> bool:
    return os.path.isfile(os.path.join(RUNTIME_DIR, "python", "python.exe")) or os.path.isfile(
        os.path.join(RUNTIME_DIR, "python", "bin", "python3")
    )


def ensure_dirs() -> None:
    for d in (VOICES_DIR, ACCOUNTS_DIR, FS_MODELS_DIR, BASE_MODELS_DIR, CACHE_DIR):
        try:
            os.makedirs(d, exist_ok=True)
        except OSError:
            pass


def base_models_ready() -> bool:
    return all(os.path.isfile(os.path.join(BASE_MODELS_DIR, f)) and os.path.getsize(os.path.join(BASE_MODELS_DIR, f)) > 1000
               for f in BASE_MODEL_FILES)


def fs_models_state() -> dict:
    """Which face-swap models are present locally."""
    swapper = os.path.isfile(os.path.join(FS_MODELS_DIR, "inswapper_128.onnx"))
    enhancer = os.path.isfile(os.path.join(FS_MODELS_DIR, "gfpgan-1024.onnx"))
    bdir = os.path.join(FS_MODELS_DIR, "buffalo_l")
    buffalo = os.path.isfile(os.path.join(bdir, "det_10g.onnx")) and os.path.isfile(
        os.path.join(bdir, "w600k_r50.onnx")
    )
    zip_present = os.path.isfile(os.path.join(FS_MODELS_DIR, "buffalo_l.zip"))
    return {"inswapper": swapper, "enhancer": enhancer, "buffalo": buffalo, "buffalo_zip": zip_present}


__all__ = [
    "APP_NAME", "APP_VERSION", "APP_ID", "APP_URL",
    "ISSUES_URL", "SECURITY_URL", "PRIVACY_URL", "NOTICE_URL",
    "ROOT", "VOICE_DIR", "FACE_DIR", "ASSETS_DIR", "CLOUD_PACK",
    "BASE_MODELS_DIR", "VOICES_DIR", "ACCOUNTS_DIR", "FS_MODELS_DIR",
    "CACHE_DIR", "RUNTIME_DIR", "LOGS_DIR",
    "BASE_MODEL_FILES", "FS_MODEL_FILES",
    "runtime_python", "runtime_has_bundled", "ensure_dirs",
    "base_models_ready", "fs_models_state",
]
