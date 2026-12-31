# -*- coding: utf-8 -*-
"""Persistent user settings for the VirtualLive «Голос» tab.

Stored in ``voice/settings.json`` (env ``RVC_SETTINGS_PATH`` / ``VL_SETTINGS_PATH``
for tests).  Every field has a sane default so an older / missing file never
breaks the launcher.  The tab edits these live: server-side values (pitch /
index_rate / protect) go to POST /config, client-side values go to the
client's control file (RVC_CONTROL_FILE).
"""
from __future__ import annotations

import json
import os
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SETTINGS_PATH = (os.environ.get("VL_SETTINGS_PATH") or os.environ.get("RVC_SETTINGS_PATH")
                 or os.path.join(HERE, "settings.json"))
_LOCK = threading.Lock()

DEFAULTS = {
    # connection mode: "auto" = Colab -> local fallback, "cloud" = Colab only,
    # "local" = local GPU only
    "mode": "auto",
    # voice quality (RVC v2 defaults: +12 semitones is the usual male->female /
    # female->higher register shift for the 48 kHz TITAN Medium voices)
    "pitch": 12.0,
    "index_rate": 1.0,
    "protect": 0.33,
    # microphone
    "mic": "",
    "out": "",
    "sensitivity": "низкая",   # низкая | средняя | высокая
    "mic_gain": 1.0,           # 0..2.5  (extra gain applied in the client)
    # output
    "out_gain": 0.7,           # 0..1.5  (what the game hears)
    "monitor": False,
    "monitor_gain": 0.8,
    "buffer": 0.8,             # seconds target buffer
    # background noise suppression (fan / PC / room) in the client
    "nr": 0.6,                 # 0..1 (0 = off)
    # voice
    "voice": "",
}


def _clamp(v, lo, hi, default):
    try:
        x = float(v)
    except Exception:  # noqa: BLE001
        return default
    if x != x:  # NaN
        return default
    return max(lo, min(hi, x))


def normalize(data: dict | None) -> dict:
    d = dict(DEFAULTS)
    if isinstance(data, dict):
        d.update({k: v for k, v in data.items() if k in DEFAULTS})
    d["mode"] = d["mode"] if d["mode"] in ("auto", "cloud", "local") else "auto"
    d["pitch"] = _clamp(d.get("pitch"), -12.0, 24.0, 12.0)
    d["index_rate"] = _clamp(d.get("index_rate"), 0.0, 1.0, 1.0)
    d["protect"] = _clamp(d.get("protect"), 0.0, 0.5, 0.33)
    d["mic_gain"] = _clamp(d.get("mic_gain"), 0.0, 2.5, 1.0)
    d["out_gain"] = _clamp(d.get("out_gain"), 0.0, 1.5, 0.7)
    d["monitor_gain"] = _clamp(d.get("monitor_gain"), 0.0, 1.5, 0.8)
    d["buffer"] = _clamp(d.get("buffer"), 0.4, 1.6, 0.8)
    d["nr"] = _clamp(d.get("nr"), 0.0, 1.0, 0.6)
    d["sensitivity"] = d["sensitivity"] if d["sensitivity"] in ("низкая", "средняя", "высокая") else "низкая"
    d["monitor"] = bool(d.get("monitor"))
    d["mic"] = str(d.get("mic") or "")
    d["out"] = str(d.get("out") or "")
    d["voice"] = str(d.get("voice") or "")
    return d


def load() -> dict:
    with _LOCK:
        try:
            with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
                return normalize(json.load(f))
        except Exception:  # noqa: BLE001
            return normalize({})


def save(data: dict) -> dict:
    d = normalize(data)
    last_exc = None
    with _LOCK:
        for attempt in range(5):
            try:
                tmp = "%s.%d.tmp" % (SETTINGS_PATH, os.getpid())
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(d, f, ensure_ascii=False, indent=2)
                os.replace(tmp, SETTINGS_PATH)
                return d
            except PermissionError as exc:  # another process / AV is reading it
                last_exc = exc
                time.sleep(0.08 * (attempt + 1))
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                break
    raise last_exc if last_exc else PermissionError("cannot write %s" % SETTINGS_PATH)


# Client-side gate presets (mirror rvc-client-rs profile()).
SENS_PRESETS = {
    "низкая":  {"gate": 0.0008, "mult": 3.0, "hang": 0.25, "agc_target": 0.050, "agc_max": 4.0},
    "средняя": {"gate": 0.0005, "mult": 2.4, "hang": 0.32, "agc_target": 0.055, "agc_max": 6.0},
    "высокая": {"gate": 0.0003, "mult": 1.8, "hang": 0.40, "agc_target": 0.060, "agc_max": 10.0},
}

# Voice quality presets (RVC v2 defaults; «Сбалансированный» = pitch +12, index 1.0)
QUALITY_PRESETS = {
    "Сбалансированный": {"pitch": 12.0, "index_rate": 1.0, "protect": 0.33},
    "Мягче / естественнее": {"pitch": 12.0, "index_rate": 0.75, "protect": 0.33},
    "Ярче тембр": {"pitch": 12.0, "index_rate": 1.0, "protect": 0.20},
    "Выше на октаву": {"pitch": 12.0, "index_rate": 1.0, "protect": 0.33},
}

# Legacy preset names from older launchers: transparently migrated so an old
# settings.json keeps working.  Any "как в …" / "like …" preset refers to the
# historical default preset and maps to the balanced one.
_LEGACY_PRESET_ALIASES = {"Как в стандарте": "Сбалансированный"}


def normalize_preset(name: str) -> str:
    if name in _LEGACY_PRESET_ALIASES:
        return _LEGACY_PRESET_ALIASES[name]
    low = (name or "").strip().lower()
    if low.startswith("как в ") or low.startswith("like "):
        return "Сбалансированный"
    return name


def client_control(settings: dict) -> dict:
    """Build the JSON payload the Rust client polls (contract in main.rs)."""
    d = normalize(settings)
    sens = SENS_PRESETS[d["sensitivity"]]
    return {
        "gate": sens["gate"],
        "mult": sens["mult"],
        "hang": sens["hang"],
        "agc_target": sens["agc_target"],
        "agc_max": sens["agc_max"],
        "mic_gain": d["mic_gain"],
        "out_gain": d["out_gain"],
        "monitor_gain": d["monitor_gain"],
        "target_buffer": d["buffer"],
        "nr": d["nr"],
    }
