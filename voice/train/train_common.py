# -*- coding: utf-8 -*-
"""Shared helpers for the RVC cloud training runtime (used by train_setup.py and
train_runner.py; stdlib only, Python 3.8+).

Layout on the Colab runtime:
  /content/train/engine/applio            pinned Applio checkout (read-only use)
  /content/train/engine/venv              training Python (torch cu128 + Applio deps)
  /content/train/engine/tools             standard_train.py, onnx_export.py, applio_patches.py
  /content/train/engine/setup.json        {"state": "installing|done|failed", ...}
  /content/train/engine/setup.log         setup log
  /content/train/engine/installed.json    version marker (idempotency)
  /content/train/jobs/<job_id>/...        one training job
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

APPLIO_COMMIT = "821af89b8716a27c612b1b107db65e1cf56033c2"
APPLIO_REPO = "https://github.com/IAHispano/Applio"
TITAN_COMMIT = "cb72bb5bb05a85f07b17a33b014b694eaa9525f7"
TITAN_URL = ("https://huggingface.co/blaise-tk/TITAN/resolve/" + TITAN_COMMIT +
             "/models/medium/48k/pretrained/{}-f048k-TITAN-Medium.pth")
TITAN_FILES = {
    "G": (452338845, "51a6dc93687f7e1a6051be3dec958289958c9c738d5c520e4fa956e7886ee153"),
    "D": (857126469, "4999a5b66aec0a9ab7e845063eeb242e47a611ab0e6260fb0b5ca44a7c5bbc44"),
}
TITAN_SUBDIR = "rvc/models/pretraineds/custom/TITAN_Medium_recommended_for_speech"
TITAN_NAMES = {"G": "G-f048k-TITAN-Medium.pth", "D": "D-f048k-TITAN-Medium.pth"}
# Version of the training tools (standard_train.py + applio_patches.py); part of
# the engine idempotency marker, so changed tools trigger a tools reinstall.
STANDARD_TRAINER_VERSION = "3.0.0"
# Python used for the training venv. Colab's default is 3.13; Applio's pinned
# requirements (scipy 1.18 wheels, torch cu128, faiss) are tested on 3.12, and
# Colab ships /usr/bin/python3.12, so prefer it when present.
VENV_PYTHON_CANDIDATES = ("/usr/bin/python3.12", "/usr/bin/python3.11", "/usr/bin/python3.13")
DEFAULT_ENGINE = "/content/train/engine"
DEFAULT_JOBS = "/content/train/jobs"


# --------------------------------------------------------------------------- #
# json / time
# --------------------------------------------------------------------------- #
def now() -> float:
    return time.time()


def read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return default


def write_json_atomic(path, obj) -> None:
    path = str(path)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp.%d" % os.getpid()
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def sha256_file(path, chunk: int = 8 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def pid_alive(pid) -> bool:
    try:
        pid = int(pid)
        if pid <= 0:
            return False
        os.kill(pid, 0)
        return True
    except Exception:  # noqa: BLE001
        return False


def tail_text(path, lines: int = 15, max_chars: int = 4000) -> list[str]:
    """Last `lines` lines of a text file, each <= 500 chars (safe for JSON)."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 65536))
            data = f.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return []
    out = []
    for ln in data.splitlines()[-lines:]:
        ln = ln.replace("\r", "").strip()
        if len(ln) > 500:
            ln = ln[:497] + "..."
        out.append(ln)
    return out


def locate_engine(engine: str | None = None):
    engine = Path(engine or os.environ.get("RVC_TRAIN_ENGINE") or DEFAULT_ENGINE)
    return {
        "root": engine,
        "applio": engine / "applio",
        "venv": engine / "venv",
        "python": engine / "venv" / "bin" / "python",
        "tools": engine / "tools",
        "installed": engine / "installed.json",
        "setup_json": engine / "setup.json",
        "setup_log": engine / "setup.log",
    }


def apply_applio_patches(applio: Path, log=print) -> None:
    """Run trainer_ref/applio_patches.py (already copied to tools/) against the checkout."""
    import importlib.util

    here = Path(__file__).resolve().parent
    patch_path = here / "applio_patches.py"
    if not patch_path.is_file():
        # fallback: copy from trainer_ref next to this file's parent
        cand = here.parent / "trainer_ref" / "applio_patches.py"
        if cand.is_file():
            shutil.copy2(cand, patch_path)
    if not patch_path.is_file():
        log("WARN: applio_patches.py not found next to train runtime; skipping patches")
        return
    spec = importlib.util.spec_from_file_location("_applio_patches", str(patch_path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.apply(str(applio))
    log("applio patches applied")


def run_cmd(cmd, cwd=None, env=None, log=None, timeout=None, check=False):
    """Run a command, streaming combined output to `log` (callable or file path)."""
    def _log(line):
        if log is None:
            return
        if callable(log):
            log(line)
        else:
            with open(log, "a", encoding="utf-8", errors="replace") as f:
                f.write(line + "\n")

    _log("$ " + " ".join(str(c) for c in cmd))
    t0 = time.time()
    proc = subprocess.Popen(list(map(str, cmd)), cwd=str(cwd) if cwd else None, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            encoding="utf-8", errors="replace", bufsize=1)
    try:
        for line in proc.stdout:
            _log(line.rstrip("\n"))
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        _log("TIMEOUT after %ss" % timeout)
        rc = 124
    _log("(exit %d, %.1fs)" % (rc, time.time() - t0))
    if check and rc != 0:
        raise RuntimeError("command failed (exit %d): %s" % (rc, " ".join(str(c) for c in cmd[:3])))
    return rc


def download_verified(url: str, dst: Path, size: int, sha256: str, log=print,
                      tries: int = 4, timeout: int = 60) -> None:
    """Download to dst with exact size+SHA-256 verification (fail closed, atomic)."""
    import urllib.request

    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_file() and dst.stat().st_size == size:
        if sha256_file(dst) == sha256:
            log("base ok: %s" % dst.name)
            return
        log("base %s has wrong sha; re-downloading" % dst.name)
        dst.unlink()
    part = dst.with_name(dst.name + ".part")
    for attempt in range(1, tries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "RVC-Colab-Trainer/1.0"})
            h = hashlib.sha256()
            got = 0
            with urllib.request.urlopen(req, timeout=timeout) as r, open(part, "wb") as f:
                total = int(r.headers.get("Content-Length") or size)
                last_report = 0.0
                while True:
                    block = r.read(4 << 20)
                    if not block:
                        break
                    f.write(block)
                    h.update(block)
                    got += len(block)
                    if time.time() - last_report > 15:
                        log("  %s: %.0f / %.0f MB" % (dst.name, got / 1e6, total / 1e6))
                        last_report = time.time()
            if got != size:
                raise IOError("short download: %d != %d" % (got, size))
            if h.hexdigest() != sha256:
                raise IOError("sha256 mismatch: %s" % h.hexdigest())
            os.replace(part, dst)
            log("downloaded %s (%d bytes, sha ok)" % (dst.name, size))
            return
        except Exception as exc:  # noqa: BLE001
            try:
                if part.exists():
                    part.unlink()
            except OSError:
                pass
            log("download %s attempt %d/%d failed: %r" % (dst.name, attempt, tries, exc))
            if attempt == tries:
                raise
            time.sleep(2 * attempt)
