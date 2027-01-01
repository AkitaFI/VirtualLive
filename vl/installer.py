# -*- coding: utf-8 -*-
"""Non-UI install logic used by the «Установка» tab (and CLI for tests).

Everything here is synchronous and reports progress through callbacks; the UI
calls these functions from worker threads.
"""
from __future__ import annotations

import os
import shutil
import sys
import threading
import time
import urllib.parse
from typing import Callable, Optional

from . import catalog, drivers, paths, plat
from . import downloads
from . import i18n

LogCb = Optional[Callable[[str], None]]
ProgressCb = Optional[Callable[[int, Optional[int]], None]]
CancelCb = Optional[Callable[[], bool]]


def _tr(template: str, *args) -> str:
    """Translate a Russian producer string template, then format it."""
    return i18n.trf(template, *args)


def _log(log: LogCb, template: str, *args) -> None:
    if log:
        try:
            log(_tr(template, *args) if args else i18n.tr(template))
        except Exception:  # noqa: BLE001
            pass


def _voice_syspath() -> None:
    if paths.VOICE_DIR not in sys.path:
        sys.path.insert(0, paths.VOICE_DIR)


def _voice_mod():
    _voice_syspath()
    import voices  # noqa: PLC0415
    return voices


# --------------------------------------------------------------------------- #
# environment check
# --------------------------------------------------------------------------- #
def environment_report() -> dict:
    """Snapshot of the installation state, shown in the install tab."""
    rep: dict = {}
    # runtime / colab
    rep["runtime"] = paths.runtime_has_bundled() or os.path.isfile(
        os.path.join(paths.VOICE_DIR, "pycolab", "Scripts", "python.exe")
    )
    rep["python"] = paths.runtime_python()

    # drivers
    try:
        rep["cable"] = drivers.virtual_cable_state()
    except Exception as exc:  # noqa: BLE001
        rep["cable"] = {"installed": False, "output": "", "input": "", "error": repr(exc)}

    # base RVC models
    missing = [f for f in paths.BASE_MODEL_FILES
               if not os.path.isfile(os.path.join(paths.BASE_MODELS_DIR, f))]
    rep["base_models"] = {"installed": not missing, "missing": missing,
                          "dir": paths.BASE_MODELS_DIR}

    # face-swap models
    fs = paths.fs_models_state()
    rep["fs_models"] = {**fs, "dir": paths.FS_MODELS_DIR,
                        "installed": bool(fs.get("inswapper") and fs.get("buffalo"))}

    # voices
    try:
        vmod = _voice_mod()
        voices = vmod.list_voices()
        rep["voices"] = {"installed": bool(voices), "count": len(voices),
                         "default": vmod.default_voice(), "items": voices}
    except Exception as exc:  # noqa: BLE001
        rep["voices"] = {"installed": False, "count": 0, "default": "", "items": [],
                         "error": repr(exc)}

    # colab accounts
    try:
        if paths.VOICE_DIR not in sys.path:
            sys.path.insert(0, paths.VOICE_DIR)
        import colab_runtime as wc  # noqa: PLC0415
        accts = wc.list_accounts()
        rep["accounts"] = {"installed": bool(accts), "count": len(accts), "items": accts}
    except Exception as exc:  # noqa: BLE001
        rep["accounts"] = {"installed": False, "count": 0, "items": [], "error": repr(exc)}

    # ssh key + colab cli
    rep["ssh_key"] = os.path.isfile(os.path.join(os.path.expanduser("~"), ".ssh", "id_ed25519"))
    try:
        import colab_runtime as wc  # noqa: PLC0415
        rep["colab_cli"] = bool(wc.colab_ready())
    except Exception:  # noqa: BLE001
        rep["colab_cli"] = False

    rep["all_ready"] = bool(
        rep["cable"].get("installed") and rep["base_models"]["installed"]
        and rep["fs_models"]["installed"] and rep["voices"]["installed"]
    )
    return rep


# --------------------------------------------------------------------------- #
# base RVC models
# --------------------------------------------------------------------------- #
def install_base_models(progress: ProgressCb = None, log: LogCb = None,
                        cancel: CancelCb = None) -> dict:
    """Download vl-base-models.zip and unpack contentvec/rmvpe/mel_basis."""
    dest_dir = paths.BASE_MODELS_DIR
    os.makedirs(dest_dir, exist_ok=True)
    if paths.base_models_ready():
        _log(log, "Базовые модели голоса уже установлены.")
        return {"ok": True, "already": True}
    spec = catalog.BASE_MODELS_ZIP
    zpath = os.path.join(paths.CACHE_DIR, spec["filename"])
    _log(log, "Скачиваю базовые модели RVC (%s)…", spec["url"])
    try:
        downloads.download(spec["url"], zpath, expected_size=spec.get("size"),
                           expected_sha256=spec.get("sha256"), progress=progress,
                           cancel=cancel, timeout=120, retries=3)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": _tr("Не удалось скачать базовые модели: %s", exc),
                "message": _tr("Проверьте интернет и повторите, либо скачайте вручную: %s", spec["url"])}
    _log(log, "Распаковываю базовые модели…")
    tmp = os.path.join(paths.CACHE_DIR, "_base_models_extract")
    shutil.rmtree(tmp, ignore_errors=True)
    try:
        downloads.safe_extract_zip(zpath, tmp, progress=None, cancel=cancel)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": _tr("Не удалось распаковать архив базовых моделей: %s", exc)}
    found = downloads.find_files(tmp, paths.BASE_MODEL_FILES)
    missing = [f for f in paths.BASE_MODEL_FILES if f not in found]
    if missing:
        return {"ok": False, "error": _tr("В архиве нет файлов: %s", ", ".join(missing))}
    for fn, src in found.items():
        downloads.copy_replace(src, os.path.join(dest_dir, fn))
    shutil.rmtree(tmp, ignore_errors=True)
    ok = paths.base_models_ready()
    _log(log, "Базовые модели голоса установлены." if ok else "Базовые модели неполные.")
    return {"ok": ok, "already": False, "dir": dest_dir}


# --------------------------------------------------------------------------- #
# face-swap models
# --------------------------------------------------------------------------- #
def _extract_buffalo(zip_path: str, dest_dir: str) -> dict:
    """Extract buffalo_l.zip so det_10g.onnx / w600k_r50.onnx land in dest_dir."""
    os.makedirs(dest_dir, exist_ok=True)
    # Reject path traversal / absolute members before extracting (defense in
    # depth: the catalog pins a SHA-256, but the helper must be safe on its own).
    with __import__("zipfile").ZipFile(zip_path) as zf:
        root = os.path.abspath(dest_dir)
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            if name.startswith("/") or ".." in name.split("/"):
                raise ValueError("unsafe path in buffalo_l.zip: %s" % info.filename)
            target = os.path.abspath(os.path.join(root, name))
            if not (target == root or target.startswith(root + os.sep)):
                raise ValueError("unsafe path in buffalo_l.zip: %s" % info.filename)
        zf.extractall(dest_dir)
    if not os.path.isfile(os.path.join(dest_dir, "det_10g.onnx")):
        for name in os.listdir(dest_dir):
            sub = os.path.join(dest_dir, name)
            if os.path.isdir(sub) and os.path.isfile(os.path.join(sub, "det_10g.onnx")):
                for fn in os.listdir(sub):
                    shutil.move(os.path.join(sub, fn), os.path.join(dest_dir, fn))
                shutil.rmtree(sub, ignore_errors=True)
                break
    ok = os.path.isfile(os.path.join(dest_dir, "det_10g.onnx")) and os.path.isfile(
        os.path.join(dest_dir, "w600k_r50.onnx")
    )
    return {"ok": ok, "dir": dest_dir}


def install_fs_models(include_enhancer: bool = True, progress: ProgressCb = None,
                      log: LogCb = None, cancel: CancelCb = None) -> dict:
    """Download inswapper_128, buffalo_l (+ gfpgan) into faceswap/models."""
    dest_dir = paths.FS_MODELS_DIR
    os.makedirs(dest_dir, exist_ok=True)
    st = paths.fs_models_state()
    results: dict = {"ok": True, "files": {}, "errors": []}

    def one(filename: str, spec: dict, extra=None) -> bool:
        dst = os.path.join(dest_dir, filename)
        if downloads.same_file(dst, spec.get("size"), spec.get("sha256")):
            _log(log, "%s уже на месте.", filename)
            results["files"][filename] = "already"
            return True
        _log(log, "Скачиваю %s (%s)…", i18n.tr(spec["title"]), downloads.human_size(spec.get("size")))
        try:
            downloads.download(spec["url"], dst, expected_size=spec.get("size"),
                               expected_sha256=spec.get("sha256"), progress=progress,
                               cancel=cancel, timeout=120, retries=3)
        except Exception as exc:  # noqa: BLE001
            results["errors"].append("%s: %s" % (filename, exc))
            results["files"][filename] = "error"
            return False
        results["files"][filename] = "downloaded"
        return True

    ok_in = one("inswapper_128.onnx", catalog.FS_MODEL_SPECS["inswapper_128.onnx"])
    ok_buf = True
    if st.get("buffalo"):
        results["files"]["buffalo_l"] = "already"
    else:
        ok_buf = one("buffalo_l.zip", catalog.FS_MODEL_SPECS["buffalo_l.zip"])
        if ok_buf:
            _log(log, "Распаковываю buffalo_l…")
            try:
                r = _extract_buffalo(os.path.join(dest_dir, "buffalo_l.zip"),
                                     os.path.join(dest_dir, "buffalo_l"))
                ok_buf = bool(r.get("ok"))
                if not ok_buf:
                    results["errors"].append(_tr("buffalo_l: не удалось распаковать"))
            except Exception as exc:  # noqa: BLE001
                ok_buf = False
                results["errors"].append("buffalo_l: %s" % exc)
    ok_enh = True
    if include_enhancer:
        ok_enh = one("gfpgan-1024.onnx", catalog.FS_MODEL_SPECS["gfpgan-1024.onnx"])
    else:
        results["files"]["gfpgan-1024.onnx"] = "skipped"

    state = paths.fs_models_state()
    results["ok"] = bool(state.get("inswapper") and state.get("buffalo") and (ok_enh or not include_enhancer))
    if results["errors"]:
        results["error"] = "; ".join(results["errors"])
    return results


# --------------------------------------------------------------------------- #
# voices
# --------------------------------------------------------------------------- #
def install_voice_from_catalog(entry: dict, progress: ProgressCb = None,
                               log: LogCb = None, cancel: CancelCb = None) -> dict:
    """Download a catalog voice zip and import it into the voice library."""
    vmod = _voice_mod()
    zpath = os.path.join(paths.CACHE_DIR, entry.get("filename") or (entry["id"] + ".zip"))
    _log(log, "Скачиваю голос «%s» (%s)…", i18n.tr(entry.get("name") or ""), downloads.human_size(entry.get("size")))
    try:
        downloads.download(entry["url"], zpath, expected_size=entry.get("size"),
                           expected_sha256=entry.get("sha256"), progress=progress,
                           cancel=cancel, timeout=180, retries=3)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": _tr("Не удалось скачать голос: %s", exc)}
    _log(log, "Устанавливаю голос в библиотеку…")
    try:
        entry_id = entry.get("id") or None
        existing = {v.get("id") for v in vmod.list_voices()}
        make_default = not bool(existing)
        res = vmod.import_voice(zpath, name=entry.get("name"), voice_id=entry_id,
                                make_default=make_default)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": _tr("Не удалось импортировать голос: %s", exc)}
    _log(log, "Голос установлен: %s (%s)", res.get("name"), res.get("id"))
    return {"ok": True, "voice": res}


def install_voice_from_file(path: str, name: str | None = None,
                            log: LogCb = None) -> dict:
    """Import a voice from a .zip / folder (standard / RVC export)."""
    vmod = _voice_mod()
    try:
        res = vmod.import_voice(path, name=name)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": _tr("Не удалось импортировать голос: %s", exc)}
    _log(log, "Голос добавлен: %s (%s)", res.get("name"), res.get("id"))
    return {"ok": True, "voice": res}


def install_voice_from_url(url: str, name: str | None = None,
                           progress: ProgressCb = None, log: LogCb = None,
                           cancel: CancelCb = None) -> dict:
    """Download a voice archive by direct URL and import it."""
    parsed = urllib.parse.urlparse(url)
    fn = os.path.basename(parsed.path) or "voice.zip"
    if not fn.lower().endswith((".zip", ".mimivoice")):
        fn += ".zip"
    zpath = os.path.join(paths.CACHE_DIR, "voices", fn)
    _log(log, "Скачиваю голос по ссылке…")
    try:
        downloads.download(url, zpath, progress=progress, cancel=cancel,
                           timeout=180, retries=3)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": _tr("Не удалось скачать: %s", exc)}
    return install_voice_from_file(zpath, name=name, log=log)


def remove_voice(voice_id: str, log: LogCb = None) -> dict:
    vmod = _voice_mod()
    try:
        vmod.remove_voice(voice_id, delete_files=True)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": _tr("Не удалось удалить голос: %s", exc)}
    _log(log, "Голос удалён: %s", voice_id)
    return {"ok": True}


__all__ = [
    "environment_report",
    "install_base_models", "install_fs_models",
    "install_voice_from_catalog", "install_voice_from_file",
    "install_voice_from_url", "remove_voice",
]
