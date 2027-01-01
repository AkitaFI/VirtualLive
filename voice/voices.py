# -*- coding: utf-8 -*-
"""Voice library for VirtualLive (RVC v2).

A *voice* is a folder under ``voice/voices/<id>/`` (env ``VL_VOICES_DIR`` /
``RVC_VOICES_DIR`` for tests/overrides) with the files the ONNX engine needs:

    voice.onnx      RVC v2 48 kHz generator (fp16)
    index.npy       ContentVec feature index (faiss-like, fp16 rows)
    rvc.json        voice metadata (base, epochs, f0_median, register, ...)
    meta.json       RVC export metadata (optional, kept for compatibility)
    reference.wav   30 s reference sample (optional)

Shared base models (contentvec.onnx, rmvpe.onnx, mel_basis.npy) live in
``cloud-pack/voice/`` (env ``VL_MODELS_DIR`` / ``RVC_MODELS_DIR``) and are
passed to the engine as --models-dir.

The registry ``<voices>/voices.json`` keeps the display order and the default:
    {"default": "<id>", "voices": [{"id": ..., "name": ..., ...}, ...]}

In the repository the registry is empty (no user voices are published); the
user's own voices are installed through the «Установка» tab (catalog / .zip /
folder / direct URL) or created with «Создать голос».

The library also knows how to import a voice from a folder/zip produced by
the standard RVC app (if installed on Windows) or by any RVC v2 export.
"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import time
import zipfile
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
WS = os.path.dirname(HERE)
VOICES_DIR = (os.environ.get("VL_VOICES_DIR") or os.environ.get("RVC_VOICES_DIR")
              or os.path.join(HERE, "voices"))
MODELS_DIR = (os.environ.get("VL_MODELS_DIR") or os.environ.get("RVC_MODELS_DIR")
              or os.path.join(WS, "cloud-pack", "voice"))
REGISTRY = os.path.join(VOICES_DIR, "voices.json")

VOICE_FILES = ("voice.onnx", "index.npy", "rvc.json", "meta.json", "reference.wav")
REQUIRED_FILES = ("voice.onnx", "index.npy")
AUDIO_EXT = (".wav", ".flac", ".mp3", ".ogg", ".m4a", ".aac", ".opus", ".webm")


# --------------------------------------------------------------------------- #
# registry
# --------------------------------------------------------------------------- #
def _empty_registry() -> dict:
    return {"default": "", "voices": []}


def load_registry() -> dict:
    try:
        # utf-8-sig: accept a UTF-8 BOM (PowerShell 5.1 Set-Content -Encoding utf8
        # and hand-edited files often have one); plain utf-8 would silently fall
        # back to an empty registry and hide every installed voice.
        with open(REGISTRY, encoding="utf-8-sig") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return _empty_registry()
        data.setdefault("voices", [])
        data.setdefault("default", "")
        return data
    except Exception:
        return _empty_registry()


def save_registry(data: dict) -> None:
    os.makedirs(VOICES_DIR, exist_ok=True)
    tmp = REGISTRY + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, REGISTRY)


def slugify(name: str) -> str:
    """ASCII id from a user-visible voice name; falls back to a timestamp."""
    s = (name or "").strip().lower()
    translit = {
        "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
        "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
        "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
        "ф": "f", "х": "h", "ц": "c", "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "",
        "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    }
    s = "".join(translit.get(ch, ch) for ch in s)
    s = re.sub(r"[^a-z0-9]+", "_", s).strip("_")
    s = s[:32]
    return s or ("voice_" + time.strftime("%Y%m%d_%H%M%S"))


def unique_id(base: str, taken: set[str] | None = None) -> str:
    reg = load_registry()
    used = {v.get("id") for v in reg.get("voices", [])}
    if taken:
        used |= set(taken)
    if base not in used:
        return base
    i = 2
    while f"{base}_{i}" in used:
        i += 1
    return f"{base}_{i}"


def voice_dir(voice_id: str) -> str:
    return os.path.join(VOICES_DIR, voice_id)


def read_meta(voice_id: str) -> dict:
    d = voice_dir(voice_id)
    out: dict[str, Any] = {}
    for fn in ("meta.json", "rvc.json"):
        try:
            with open(os.path.join(d, fn), encoding="utf-8") as f:
                out.update(json.load(f))
        except Exception:
            pass
    return out


def list_voices(only_valid: bool = True) -> list[dict]:
    """Registry entries enriched with what is actually on disk."""
    reg = load_registry()
    out = []
    for v in reg.get("voices", []):
        vid = v.get("id")
        if not vid:
            continue
        d = voice_dir(vid)
        have = all(os.path.isfile(os.path.join(d, f)) for f in REQUIRED_FILES)
        if only_valid and not have:
            continue
        meta = read_meta(vid)
        out.append({
            "id": vid,
            "name": v.get("name") or meta.get("name") or vid,
            "base": v.get("base") or meta.get("base") or "",
            "epochs": v.get("epochs") or meta.get("epochs") or meta.get("onnx_epoch") or 0,
            "f0_median": v.get("f0_median") or meta.get("f0_median") or 0,
            "register": v.get("register") or meta.get("register") or "",
            "source": v.get("source") or meta.get("source") or "",
            "created_at": v.get("created_at") or meta.get("created_at") or "",
            "default": vid == reg.get("default"),
        })
    return out


def default_voice() -> str:
    reg = load_registry()
    d = reg.get("default")
    valid = {v["id"] for v in list_voices()}
    if d in valid:
        return d
    return next(iter(valid), "")


def set_default(voice_id: str) -> None:
    reg = load_registry()
    reg["default"] = voice_id
    save_registry(reg)


def register_voice(voice_id: str, name: str, meta: dict | None = None, make_default: bool = False) -> None:
    reg = load_registry()
    meta = meta or {}
    entry = {
        "id": voice_id,
        "name": name or meta.get("name") or voice_id,
        "base": meta.get("base") or "",
        "epochs": meta.get("epochs") or meta.get("onnx_epoch") or 0,
        "f0_median": meta.get("f0_median") or 0,
        "register": meta.get("register") or "",
        "source": meta.get("source") or "",
        "created_at": meta.get("created_at") or time.strftime("%Y-%m-%d %H:%M"),
    }
    for i, v in enumerate(reg["voices"]):
        if v.get("id") == voice_id:
            reg["voices"][i] = {**v, **entry}
            break
    else:
        reg["voices"].append(entry)
    if make_default or not reg.get("default"):
        reg["default"] = voice_id
    save_registry(reg)


def remove_voice(voice_id: str, delete_files: bool = True) -> None:
    reg = load_registry()
    reg["voices"] = [v for v in reg["voices"] if v.get("id") != voice_id]
    if reg.get("default") == voice_id:
        reg["default"] = reg["voices"][0]["id"] if reg["voices"] else ""
    save_registry(reg)
    if delete_files:
        shutil.rmtree(voice_dir(voice_id), ignore_errors=True)


# --------------------------------------------------------------------------- #
# import
# --------------------------------------------------------------------------- #
def _find_voice_root(folder: str) -> str | None:
    """Folder that contains voice.onnx (searches one level of subdirs too)."""
    if os.path.isfile(os.path.join(folder, "voice.onnx")):
        return folder
    for root, dirs, files in os.walk(folder):
        if "voice.onnx" in files:
            return root
        depth = root[len(folder):].count(os.sep)
        if depth >= 2:
            dirs[:] = []
    return None


def _extract_zip(zip_path: str, dest: str) -> None:
    os.makedirs(dest, exist_ok=True)
    with zipfile.ZipFile(zip_path) as z:
        for info in z.infolist():
            name = info.filename.replace("\\", "/")
            if name.startswith("/") or ".." in name.split("/"):
                raise ValueError("unsafe path in zip: %s" % info.filename)
            z.extract(info, dest)


def import_voice(source: str, name: str | None = None, voice_id: str | None = None,
                 make_default: bool = False) -> dict:
    """Import a voice from a folder or zip. Returns the registry entry."""
    source = os.path.abspath(source)
    if not os.path.exists(source):
        raise FileNotFoundError(source)
    tmp = None
    try:
        if os.path.isfile(source) and zipfile.is_zipfile(source):
            tmp = os.path.join(HERE, "logs", "_import_" + str(int(time.time() * 1000)))
            _extract_zip(source, tmp)
            root = _find_voice_root(tmp)
        elif os.path.isdir(source):
            root = _find_voice_root(source)
        else:
            root = None
        if not root:
            raise ValueError("в источнике нет voice.onnx (это не RVC-голос)")

        rvc_json = {}
        try:
            with open(os.path.join(root, "rvc.json"), encoding="utf-8") as f:
                rvc_json = json.load(f)
        except Exception:
            pass
        meta_json = {}
        try:
            with open(os.path.join(root, "meta.json"), encoding="utf-8") as f:
                meta_json = json.load(f)
        except Exception:
            pass
        # .mimivoice archives carry a manifest next to voice/ (name differs by version)
        mf = {}
        for cand in (os.path.join(os.path.dirname(root), "mimivoice.json"),
                     os.path.join(root, "mimivoice.json"),
                     os.path.join(os.path.dirname(root), "meta.json")):
            try:
                with open(cand, encoding="utf-8") as f:
                    mf = json.load(f)
                if isinstance(mf, dict):
                    break
            except Exception:
                mf = {}

        def _manifest_name(m: dict) -> str:
            if not isinstance(m, dict):
                return ""
            for key in ("name", "title", "voice_name", "display_name"):
                v = m.get(key)
                if isinstance(v, str) and v.strip():
                    return v.strip()
            voice = m.get("voice")
            if isinstance(voice, dict):
                return _manifest_name(voice)
            return ""

        display = (name or "").strip() or _manifest_name(mf) or meta_json.get("name") or os.path.basename(root)
        if display in ("voice", "rvc_voice", "voice_export"):
            display = (meta_json.get("id") or _manifest_name(mf) or (mf.get("id") if isinstance(mf, dict) else "")) or "voice"
        vid = (voice_id or "").strip() or slugify(display or rvc_json.get("base") or "voice")
        vid = unique_id(vid)
        dst = voice_dir(vid)
        os.makedirs(dst, exist_ok=True)
        for fn in VOICE_FILES:
            src = os.path.join(root, fn)
            if os.path.isfile(src):
                shutil.copy2(src, os.path.join(dst, fn))
        # make sure a minimal rvc.json exists
        if not os.path.isfile(os.path.join(dst, "rvc.json")):
            with open(os.path.join(dst, "rvc.json"), "w", encoding="utf-8") as f:
                json.dump({"sr": 48000, "version": "v2", "vocoder": "HiFi-GAN",
                           "base": rvc_json.get("base", "titan_medium")}, f, indent=2)
        if not os.path.isfile(os.path.join(dst, "meta.json")):
            with open(os.path.join(dst, "meta.json"), "w", encoding="utf-8") as f:
                json.dump({"kind": "rvc", "id": vid, "name": display,
                           "created_at": time.strftime("%Y-%m-%d %H:%M"),
                           "source": meta_json.get("source", "import")}, f, ensure_ascii=False, indent=2)
        meta = read_meta(vid)
        register_voice(vid, display, meta, make_default=make_default)
        return {"id": vid, "name": display, "dir": dst}
    finally:
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)


def export_voice(voice_id: str, out_path: str | None = None) -> str:
    """Pack a voice into a .zip (portable layout: voice/... + mimivoice.json)."""
    d = voice_dir(voice_id)
    if not os.path.isfile(os.path.join(d, "voice.onnx")):
        raise FileNotFoundError("голос не найден: %s" % voice_id)
    meta = read_meta(voice_id)
    # registry display name wins over the (often generic) meta.json name
    disp = next((v.get("name") for v in load_registry().get("voices", []) if v.get("id") == voice_id), "") or meta.get("name") or voice_id
    if not out_path:
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", voice_id)
        out_path = os.path.join(HERE, "logs", f"{safe}.zip")
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_STORED) as z:
        for fn in VOICE_FILES:
            p = os.path.join(d, fn)
            if os.path.isfile(p):
                z.write(p, "voice/" + fn)
        z.writestr("mimivoice.json", json.dumps({
            "schema": 1, "kind": "rvc", "name": disp,
            "voice": {"id": voice_id, "name": disp},
        }, ensure_ascii=False, indent=2))
    return out_path


def standard_voices_root() -> str | None:
    """Best-effort lookup of voices installed by the standard RVC app (optional import source).

    Windows: %LOCALAPPDATA%\\Packages\\<standard-app-package>\\LocalCache\\Local\\<App>\\voices;
    macOS/Linux: the app is not available there, so return None.
    (Legacy alias: :func:`standard_voices_root`.)
    """
    import sys
    if not sys.platform.startswith("win"):
        return None
    base = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Packages")
    if not os.path.isdir(base):
        return None
    for name in os.listdir(base):
        low = name.lower()
        if low.startswith("rednodeapps.mimicore"):
            # keep looking in the well-known standard-app data folder; the
            # package id itself is an upstream identifier, not UI branding.
            p = os.path.join(base, name, "LocalCache", "Local", "Mimicore", "voices")
            if os.path.isdir(p):
                return p
    return None


def scan_standard() -> list[dict]:
    """Existing RVC voices in the standard app's data folder (optional import source)."""
    root = standard_voices_root()
    out = []
    if not root:
        return out
    for name in sorted(os.listdir(root)):
        d = os.path.join(root, name)
        if not os.path.isdir(d) or not os.path.isfile(os.path.join(d, "voice.onnx")):
            continue
        meta = {}
        for fn in ("meta.json", "rvc.json"):
            try:
                with open(os.path.join(d, fn), encoding="utf-8") as f:
                    meta.update(json.load(f))
            except Exception:
                pass
        out.append({"id": name, "name": meta.get("name") or name, "path": d,
                    "base": meta.get("base", ""), "epochs": meta.get("epochs", 0),
                    "f0_median": meta.get("f0_median", 0), "register": meta.get("register", "")})
    return out


# Backwards-compatible aliases (older callers / train_manager fallback).
mimicore_voices_root = standard_voices_root
scan_mimicore = scan_standard


# --------------------------------------------------------------------------- #
# migration of legacy single-voice layouts
# --------------------------------------------------------------------------- #
def migrate_single_voice() -> bool:
    """Seed the library from a legacy single-voice folder, if present (idempotent).

    Older builds kept the voice directly in ``cloud-pack/voice/`` (voice.onnx +
    index.npy next to the base models).  If the registry is empty and such a
    folder exists, it is imported under the generic id ``voice`` (never a
    hardcoded personal id).  Returns True when a voice was imported.
    """
    os.makedirs(VOICES_DIR, exist_ok=True)
    src = MODELS_DIR
    if not (os.path.isfile(os.path.join(src, "voice.onnx"))
            and os.path.isfile(os.path.join(src, "index.npy"))):
        return False
    reg = load_registry()
    if [v for v in reg.get("voices", []) if v.get("id")]:
        return False
    dst = voice_dir("voice")
    os.makedirs(dst, exist_ok=True)
    for fn in VOICE_FILES:
        s = os.path.join(src, fn)
        if os.path.isfile(s):
            shutil.copy2(s, os.path.join(dst, fn))
    meta = read_meta("voice")
    register_voice("voice", meta.get("name") or "voice", meta, make_default=True)
    return True


def migrate_legacy_voices(old_root: str) -> int:
    """Import voices (folders or a zip) from a legacy directory, e.g. an old rvc-cloud/voices.

    Never copies accounts/tokens; only voice folders with voice.onnx+index.npy.
    Returns the number of voices imported.
    """
    n = 0
    if not old_root or not os.path.isdir(old_root):
        return 0
    for name in sorted(os.listdir(old_root)):
        d = os.path.join(old_root, name)
        if os.path.isdir(d) and os.path.isfile(os.path.join(d, "voice.onnx")):
            try:
                import_voice(d, name=name)
                n += 1
            except Exception:  # noqa: BLE001
                pass
    for z in sorted(glob.glob(os.path.join(old_root, "*.zip"))):
        try:
            import_voice(z)
            n += 1
        except Exception:  # noqa: BLE001
            pass
    return n


if __name__ == "__main__":
    import sys

    migrate_single_voice()
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "import":
        print(json.dumps(import_voice(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None), ensure_ascii=False))
    elif cmd == "scan":
        print(json.dumps(scan_standard(), ensure_ascii=False, indent=2))
    elif cmd == "export":
        print(export_voice(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None))
    elif cmd == "set-default":
        set_default(sys.argv[2])
        print("default:", default_voice())
    elif cmd == "remove":
        remove_voice(sys.argv[2])
        print("voices:", [v["id"] for v in list_voices()])
    else:
        print(json.dumps({"default": default_voice(), "voices": list_voices()}, ensure_ascii=False, indent=2))
