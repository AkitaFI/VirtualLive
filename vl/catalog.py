# -*- coding: utf-8 -*-
"""Download catalog: release assets, base models, face models and voices.

All big files live in GitHub Releases (or third-party origins) and are pulled
on demand by the install tab; the repository and the installers contain no
models, voices, accounts or keys.

Override the release base for testing with ``VL_RELEASE_BASE`` (e.g. a local
file server) and the whole catalog with ``VL_CATALOG_FILE`` (path to JSON).
"""
from __future__ import annotations

import json
import os

from . import paths

RELEASE_TAG = "v1.1.0"
RELEASE_BASE = os.environ.get(
    "VL_RELEASE_BASE",
    "https://github.com/AkitaFI/VirtualLive/releases/download/%s" % RELEASE_TAG,
).rstrip("/")

# --------------------------------------------------------------------------- #
# base RVC models (contentvec / rmvpe / mel_basis) -> cloud-pack/voice
# --------------------------------------------------------------------------- #
BASE_MODELS_ZIP = {
    "filename": "vl-base-models.zip",
    "url": RELEASE_BASE + "/vl-base-models.zip",
    "size": int(os.environ.get("VL_BASE_MODELS_SIZE", "0") or 0) or 262389731,
    "sha256": os.environ.get("VL_BASE_MODELS_SHA256", "")
    or "fd13cc547448bed90782969da0844d5644f0f95f1620744c34790c860111727f",
    "files": ["contentvec.onnx", "rmvpe.onnx", "mel_basis.npy"],
}

# --------------------------------------------------------------------------- #
# face swap models -> faceswap/models
# --------------------------------------------------------------------------- #
HF = "https://huggingface.co/hacksider/deep-live-cam/resolve/main/"
FS_MODEL_SPECS = {
    "inswapper_128.onnx": {
        "url": HF + "inswapper_128.onnx",
        "size": 554253681,
        "sha256": "e4a3f08c753cb72d04e10aa0f7dbe3deebbf39567d4ead6dce08e98aa49e16af",
        "required": True,
        "title": "InsightFace inswapper 128 (замена лиц)",
    },
    "gfpgan-1024.onnx": {
        "url": HF + "gfpgan-1024.onnx",
        "size": 365875079,
        "sha256": "ee8dd6415e388b3a410689d5d9395a2bf50b5973b588421ebfa57bc266f19e24",
        "required": False,
        "title": "GFPGAN 1024 (улучшение лица, опционально)",
    },
    "buffalo_l.zip": {
        "url": "https://github.com/deepinsight/insightface/releases/download/model-zoo/buffalo_l.zip",
        "size": 288621354,
        "sha256": "80ffe37d8a5940d59a7384c201a2a38d4741f2f3c51eef46ebb28218a7b0ca2f",
        "required": True,
        "title": "InsightFace buffalo_l (детекция лиц)",
    },
}

# --------------------------------------------------------------------------- #
# voices available for download
# --------------------------------------------------------------------------- #
VOICE_CATALOG = [
    {
        "id": "rvc_voice",
        "name": "Демо-голос Amelia",
        "description": "RVC v2, 48 кГц, база TITAN Medium, 216 эпох. Женский регистр (Alto). "
                       "Устанавливается в библиотеку голосов и сразу доступен для смены голоса.",
        "filename": "voice-demo.zip",
        "url": RELEASE_BASE + "/voice-demo.zip",
        "size": int(os.environ.get("VL_VOICE_DEMO_SIZE", "0") or 0) or 127382500,
        "sha256": os.environ.get("VL_VOICE_DEMO_SHA256", "")
        or "11ab424d5488a449b27b46ad743ccbc10d7c950b1c675a3f8031923e25885188",
    },
]

# --------------------------------------------------------------------------- #
# virtual audio drivers
# --------------------------------------------------------------------------- #
VBCABLE = {
    "title": "VB-Audio Virtual Cable",
    "page": "https://vb-audio.com/Cable/",
    "url": "https://download.vb-audio.com/Download_CABLE/VBCABLE_Driver_Pack45.zip",
    "size": 1318877,
    "sha256": "b950e39f01af1d04ea623c8f6d8eb9b6ea5c477c637295fabf20631c85116bfb",
    "note": "VB-CABLE — donationware от Vincent Burel (vb-audio.com). Установщик "
            "VirtualLive не включает его в себя, а скачивает официальный пакет с сайта автора.",
}

BLACKHOLE = {
    "title": "BlackHole 2ch",
    "page": "https://existential.audio/blackhole/",
    "url": "https://existential.audio/downloads/BlackHole2ch-0.7.1.pkg",
    "version": "0.7.1",
    "note": "BlackHole — бесплатный виртуальный аудиодрайвер с открытым исходным кодом "
            "(GPL-3.0) для macOS. Скачивается с официального сайта.",
}

PIPEWIRE_NOTE = (
    "В Linux виртуальный кабель создаётся без root-прав: виртуальное sink-устройство "
    "PipeWire/PulseAudio «VirtualLive_Cable». Если PipeWire не запущен, будет использован "
    "PulseAudio (pactl)."
)


def voice_catalog() -> list[dict]:
    """Catalog of downloadable voices (repo JSON if reachable, else built-in)."""
    override = (os.environ.get("VL_CATALOG_FILE") or "").strip()
    if override and os.path.isfile(override):
        try:
            with open(override, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                data = data.get("voices") or []
            if isinstance(data, list) and data:
                return data
        except Exception:  # noqa: BLE001
            pass
    return list(VOICE_CATALOG)


def release_info() -> dict:
    return {
        "tag": RELEASE_TAG,
        "base": RELEASE_BASE,
        "base_models": BASE_MODELS_ZIP,
        "voice_catalog": voice_catalog(),
        "fs_models": FS_MODEL_SPECS,
    }


__all__ = [
    "RELEASE_TAG", "RELEASE_BASE", "BASE_MODELS_ZIP", "FS_MODEL_SPECS",
    "VOICE_CATALOG", "VBCABLE", "BLACKHOLE", "PIPEWIRE_NOTE",
    "voice_catalog", "release_info",
]
