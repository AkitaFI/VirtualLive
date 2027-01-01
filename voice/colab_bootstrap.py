# -*- coding: utf-8 -*-
"""Bootstrap the RVC streaming server on a Colab T4 runtime (VirtualLive).

The PC (this app) serves its files over the reverse SSH tunnel on
``http://127.0.0.1:19000`` (root = app root).  The runtime pulls everything it
needs directly from there -- no voice-pack zip and no external mirrors:

  1. verify GPU (``nvidia-smi``)
  2. install the python deps of the server (onnxruntime-gpu / scipy / ...)
  3. base models:  /cloud-pack/voice/{contentvec.onnx,rmvpe.onnx,mel_basis.npy}
                   -> /content/cloud-pack/voice/
  4. voice files:  /voice/voices/<id>/{voice.onnx,index.npy,rvc.json,
                   meta.json,reference.wav} -> /content/voices/<id>/
  5. seed /content/voices/voices.json (generic registry, default = boot voice)
  6. start server_streaming.py detached on 127.0.0.1:8765 in multi-voice mode:
     --voices-dir /content/voices --models-dir /content/cloud-pack/voice
     --voice <boot>
     and wait until it logs "listening on"

The boot voice id is generic: env ``RVC_BOOT_VOICE`` (id from the local voice
registry) or the ``default`` of the registry already present on the runtime.
A legacy ``/content/RVC-Voice-Cloud-Pack.zip`` is used as an optional fallback
only if it exists or can be fetched from the PC; it is never required.

Environment overrides (used by tests and advanced setups):
  RVC_BOOT_VOICE        voice id to seed/start (required in practice)
  RVC_PC_BASE           PC static server base (default http://127.0.0.1:19000)
  RVC_CONTENT           runtime root (default /content)
  RVC_SERVER_PORT       server port (default 8765)
  RVC_SERVER_PY         server script (default <runtime>/rvc-cloud/server_streaming.py)
  RVC_SKIP_GPU_CHECK=1  do not require nvidia-smi (tests / CPU boxes)
  RVC_SKIP_PIP=1        skip pip install
  RVC_SKIP_SERVER=1     only prepare files + registry, do not start the server
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

PC_BASE = os.environ.get("RVC_PC_BASE", "http://127.0.0.1:19000").rstrip("/")
CONTENT = Path(os.environ.get("RVC_CONTENT", "/content"))
ROOT = CONTENT / "rvc-cloud"
PACK = CONTENT / "cloud-pack"
MODELS = PACK / "voice"
VOICES = CONTENT / "voices"
ZIP_LOCAL = CONTENT / "RVC-Voice-Cloud-Pack.zip"
PORT = int(os.environ.get("RVC_SERVER_PORT", "8765"))
LOG = CONTENT / "rvc-bootstrap.log"
BOOT_VOICE = os.environ.get("RVC_BOOT_VOICE", "").strip()
VOICE_FILES = ("voice.onnx", "index.npy", "rvc.json", "meta.json", "reference.wav")
REQUIRED_VOICE_FILES = ("voice.onnx", "index.npy")
SHARED_BASE = ("contentvec.onnx", "rmvpe.onnx", "mel_basis.npy")
SERVER_PY = Path(os.environ.get("RVC_SERVER_PY", str(ROOT / "server_streaming.py")))


def log(msg):
    line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
    print(line, flush=True)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------------- #
# pulling files from the PC over the tunnel (or a direct URL)
# --------------------------------------------------------------------------- #
def _url_for(rel: str) -> str:
    """PC static URL for an app-root-relative path (URL-encoded per segment)."""
    rel = rel.replace("\\", "/").lstrip("/")
    return PC_BASE + "/" + "/".join(urllib.parse.quote(p) for p in rel.split("/"))


def pull_file(url: str, dst, min_size: int = 1000, tries: int = 3, timeout: int = 600) -> bool:
    """Download url -> dst atomically (.part + rename). Verifies length/size."""
    dst = Path(dst)
    if dst.is_file() and dst.stat().st_size >= min_size:
        return True
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".part")
    last = None
    for i in range(1, tries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "VirtualLive/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r, open(tmp, "wb") as f:
                want = r.headers.get("Content-Length")
                while True:
                    b = r.read(1 << 20)
                    if not b:
                        break
                    f.write(b)
            got = tmp.stat().st_size
            if want is not None and want.isdigit() and int(want) != got:
                raise IOError("size %d != Content-Length %s" % (got, want))
            if got < min_size:
                raise IOError("too small: %d bytes" % got)
            os.replace(tmp, dst)
            return True
        except Exception as e:  # noqa: BLE001
            last = e
            log("pull retry %d/%d for %s: %r" % (i, tries, url, e))
            try:
                tmp.unlink()
            except OSError:
                pass
            time.sleep(2)
    log("pull failed: %s (%r)" % (url, last))
    return False


def pull_from_pc(rel: str, dst, min_size: int = 1000, tries: int = 3) -> bool:
    return pull_file(_url_for(rel), dst, min_size=min_size, tries=tries)


# --------------------------------------------------------------------------- #
# optional legacy zip fallback
# --------------------------------------------------------------------------- #
def _zip_from_pc() -> bool:
    """Best effort: fetch RVC-Voice-Cloud-Pack.zip from the PC if it exists there."""
    try:
        req = urllib.request.Request(_url_for("RVC-Voice-Cloud-Pack.zip"),
                                     method="HEAD", headers={"User-Agent": "VirtualLive/1.0"})
        with urllib.request.urlopen(req, timeout=10) as r:
            size = int(r.headers.get("Content-Length") or 0)
        if size > 1_000_000:
            log("legacy voice pack found on PC (%d bytes) — downloading as fallback" % size)
            return pull_file(_url_for("RVC-Voice-Cloud-Pack.zip"), ZIP_LOCAL, min_size=1_000_000,
                             tries=2, timeout=900)
    except Exception:  # noqa: BLE001
        pass
    return False


def unzip_pack() -> bool:
    """Extract a legacy pack (cloud-pack/voice + voice/) if present. True if models appeared."""
    zpath = ZIP_LOCAL
    if not zpath.is_file():
        if not _zip_from_pc():
            return False
    try:
        tmpdir = CONTENT / "_pack_extract"
        shutil.rmtree(tmpdir, ignore_errors=True)
        tmpdir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zpath) as z:
            bad = z.testzip()
            if bad:
                log("corrupt zip entry: %s" % bad)
                return False
            # zip-slip guard for the optional legacy pack: reject absolute / ..
            root_s = str(tmpdir.resolve())
            for info in z.infolist():
                name = info.filename.replace("\\", "/")
                if name.startswith("/") or ".." in name.split("/"):
                    log("pack: unsafe path in zip: %s" % info.filename)
                    return False
                target = os.path.abspath(os.path.join(root_s, name))
                if not (target == root_s or target.startswith(root_s + os.sep)):
                    log("pack: unsafe path in zip: %s" % info.filename)
                    return False
            z.extractall(tmpdir)
        # 1) base models: any dir holding all three SHARED_BASE files
        found_models = None
        for p in tmpdir.rglob("contentvec.onnx"):
            if all((p.parent / f).is_file() for f in SHARED_BASE):
                found_models = p.parent
                break
        if found_models:
            MODELS.mkdir(parents=True, exist_ok=True)
            for f in SHARED_BASE:
                shutil.copy2(found_models / f, MODELS / f)
            log("pack: base models extracted -> %s" % MODELS)
        # 2) a voice dir inside the pack (voice.onnx + index.npy) -> /content/voices/<pack voice>
        for p in tmpdir.rglob("voice.onnx"):
            if not (p.parent / "index.npy").is_file():
                continue
            vid = BOOT_VOICE or "pack_voice"
            dst = VOICES / vid
            dst.mkdir(parents=True, exist_ok=True)
            for f in VOICE_FILES:
                src = p.parent / f
                if src.is_file():
                    shutil.copy2(src, dst / f)
            log("pack: voice %s extracted -> %s" % (vid, dst))
            break
        shutil.rmtree(tmpdir, ignore_errors=True)
        return all((MODELS / f).is_file() for f in SHARED_BASE)
    except Exception as e:  # noqa: BLE001
        log("pack extract failed: %r" % (e,))
        return False


# --------------------------------------------------------------------------- #
# models + voice
# --------------------------------------------------------------------------- #
def ensure_base_models() -> bool:
    """Pull contentvec/rmvpe/mel_basis from the PC (zip fallback if unavailable)."""
    MODELS.mkdir(parents=True, exist_ok=True)
    missing = [f for f in SHARED_BASE
               if not (MODELS / f).is_file() or (MODELS / f).stat().st_size < 1000]
    if not missing:
        log("base models already on runtime")
        return True
    log("pulling base models from PC (%s)…" % ", ".join(missing))
    ok = True
    for f in missing:
        if not pull_from_pc("cloud-pack/voice/" + f, MODELS / f, min_size=1000):
            ok = False
            break
    if ok:
        log("base models ready: %s" % ", ".join("%s=%d" % (f, (MODELS / f).stat().st_size) for f in SHARED_BASE))
        return True
    log("direct base-model pull failed; trying legacy voice pack…")
    if unzip_pack() and all((MODELS / f).is_file() for f in SHARED_BASE):
        log("base models restored from legacy pack")
        return True
    return False


def _local_voice_ids() -> list[str]:
    out = []
    if VOICES.is_dir():
        for n in sorted(os.listdir(VOICES)):
            d = VOICES / n
            if d.is_dir() and all((d / f).is_file() for f in REQUIRED_VOICE_FILES):
                out.append(n)
    return out


def _registry_default() -> str:
    try:
        reg = json.loads((VOICES / "voices.json").read_text(encoding="utf-8"))
        if isinstance(reg, dict):
            return str(reg.get("default") or "")
    except Exception:  # noqa: BLE001
        pass
    return ""


def ensure_voice(voice_id: str) -> bool:
    """Pull voice_id files from PC -> /content/voices/<id>/ (or use the legacy pack)."""
    voice_id = (voice_id or "").strip()
    if not voice_id:
        log("voice id is empty: set RVC_BOOT_VOICE")
        return False
    vdir = VOICES / voice_id
    vdir.mkdir(parents=True, exist_ok=True)
    missing = [f for f in REQUIRED_VOICE_FILES
               if not (vdir / f).is_file() or (vdir / f).stat().st_size < 1000]
    if not missing:
        log("voice %s already on runtime" % voice_id)
        return True
    log("pulling voice '%s' from PC (%s)…" % (voice_id, ", ".join(missing)))
    for f in VOICE_FILES:
        dst = vdir / f
        if dst.is_file() and dst.stat().st_size >= 1000:
            continue
        # meta/reference are optional: do not fail the bootstrap on them
        ok = pull_from_pc("voice/voices/%s/%s" % (voice_id, f), dst,
                          min_size=1000 if f in REQUIRED_VOICE_FILES else 1, tries=3)
        if not ok and f in REQUIRED_VOICE_FILES and unzip_pack():
            ok = dst.is_file() and dst.stat().st_size >= 1000
        if not ok and f in REQUIRED_VOICE_FILES:
            log("voice files missing for '%s' (%s)" % (voice_id, f))
            return False
    if not all((vdir / f).is_file() and (vdir / f).stat().st_size >= 1000 for f in REQUIRED_VOICE_FILES):
        log("voice files missing for '%s'" % voice_id)
        return False
    log("voice %s ready: %s" % (voice_id, ", ".join(
        "%s=%d" % (f, (vdir / f).stat().st_size) for f in VOICE_FILES if (vdir / f).is_file())))
    return True


def _meta_for(voice_id: str) -> dict:
    out: dict = {}
    for fn in ("meta.json", "rvc.json"):
        try:
            data = json.loads((VOICES / voice_id / fn).read_text(encoding="utf-8"))
            if isinstance(data, dict):
                out.update(data)
        except Exception:  # noqa: BLE001
            pass
    return out


def seed_registry(voice_id: str) -> dict:
    """Write /content/voices/voices.json generically (no hardcoded voice id).

    Keeps existing valid entries, adds/refreshes the boot voice from its
    meta.json/rvc.json, and makes the boot voice the default only when the
    registry has no valid default.
    """
    reg: dict = {"default": "", "voices": []}
    reg_path = VOICES / "voices.json"
    try:
        if reg_path.is_file():
            old = json.loads(reg_path.read_text(encoding="utf-8"))
            if isinstance(old, dict):
                reg.update(old)
                if not isinstance(reg.get("voices"), list):
                    reg["voices"] = []
    except Exception:  # noqa: BLE001
        pass
    local = set(_local_voice_ids())
    reg["voices"] = [v for v in reg["voices"]
                     if isinstance(v, dict) and v.get("id") in local]
    ids = {v.get("id") for v in reg["voices"]}
    if voice_id in local and voice_id not in ids:
        meta = _meta_for(voice_id)
        reg["voices"].insert(0, {
            "id": voice_id,
            "name": meta.get("name") or voice_id,
            "base": meta.get("base", ""),
            "epochs": meta.get("epochs") or meta.get("onnx_epoch") or 0,
            "f0_median": meta.get("f0_median", 0),
            "register": meta.get("register", ""),
            "source": meta.get("source", ""),
            "created_at": meta.get("created_at", ""),
        })
    elif voice_id in local:
        # refresh metadata of an existing entry (name may have been generic)
        meta = _meta_for(voice_id)
        for v in reg["voices"]:
            if v.get("id") == voice_id:
                for k in ("base", "epochs", "f0_median", "register", "source"):
                    if meta.get(k) and not v.get(k):
                        v[k] = meta[k]
                break
    ids = {v.get("id") for v in reg["voices"]}
    if reg.get("default") not in ids:
        reg["default"] = voice_id if voice_id in ids else (sorted(ids)[0] if ids else "")
    tmp = reg_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(reg, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, reg_path)
    log("voices registry: default=%s, %d entries (%s)" % (
        reg.get("default"), len(reg["voices"]), ", ".join(sorted(ids))))
    return reg


# --------------------------------------------------------------------------- #
# server
# --------------------------------------------------------------------------- #
def deps_installed() -> bool:
    try:
        import onnxruntime  # noqa: F401
        import scipy  # noqa: F401
        import soundfile  # noqa: F401
        import numpy  # noqa: F401
        import requests  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


def install_deps() -> None:
    if deps_installed():
        log("server deps already installed")
        return
    for pkgs in (["onnxruntime-gpu", "scipy", "soundfile", "requests"],
                 ["onnxruntime", "scipy", "soundfile", "requests"]):
        r = subprocess.run([sys.executable, "-m", "pip", "install", "-q", *pkgs],
                           capture_output=True, text=True)
        if r.returncode == 0:
            log("pip ok: " + " ".join(pkgs))
            return
        log("pip failed for %s: %s" % (pkgs[0], (r.stderr or "")[-300:]))


def _threads() -> int:
    """ONNX Runtime intra-op threads for the Colab T4 (env RVC_THREADS).

    Colab T4 VMs have 2 vCPUs; onnxruntime's default auto thread count is fine
    but an explicit RVC_THREADS (default 4: the T4 path is GPU-bound, CPU
    threads only drive RMVPE/ContentVec/IO) avoids oversubscription on small
    VMs and gives a predictable value in /health and the server log.
    """
    try:
        n = int(os.environ.get("RVC_THREADS", "4") or 4)
    except ValueError:
        n = 4
    return max(1, min(n, 16))


def start_server(voice_id: str) -> bool:
    """Start server_streaming.py detached and wait for 'listening on'."""
    if not SERVER_PY.is_file():
        log("server script not found: %s" % SERVER_PY)
        return False
    srv_log = CONTENT / "rvc-server.log"
    threads = _threads()
    env = dict(os.environ, PYTHONUNBUFFERED="1", OMP_NUM_THREADS=str(max(1, min(threads, 8))),
               RVC_THREADS=str(threads))
    cmd = [
        sys.executable, "-u", str(SERVER_PY),
        "--host", "127.0.0.1",
        "--port", str(PORT), "--voices-dir", str(VOICES), "--models-dir", str(MODELS),
        "--voice", voice_id,
        "--block", "0.5", "--context", "0.32", "--fade", "0.03",
        "--pitch", "12", "--index-rate", "1.0", "--index-device", "auto",
        "--threads", str(threads),
    ]
    with open(srv_log, "w", encoding="utf-8", errors="replace") as lf:
        srv = subprocess.Popen(cmd, cwd=str(SERVER_PY.parent), stdout=lf, stderr=subprocess.STDOUT,
                               stdin=subprocess.DEVNULL, env=env, start_new_session=True)
    log("server pid %s (boot voice=%s, threads=%s), waiting for model load..." %
        (srv.pid, voice_id, threads))
    t0 = time.time()
    ready = False
    while time.time() - t0 < 600:
        time.sleep(1.0)
        try:
            txt = srv_log.read_text(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            txt = ""
        if "listening on" in txt:
            ready = True
            break
        if srv.poll() is not None:
            log("server died:\n" + txt[-2500:])
            break
    if not ready:
        try:
            txt = srv_log.read_text(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            txt = ""
        raise SystemExit("server not ready:\n" + txt[-2500:])
    log("server ready in %.0fs (threads=%d)" % (time.time() - t0, threads))
    log("server log tail:\n" + srv_log.read_text(encoding="utf-8", errors="replace")[-900:])
    return True


def main(argv=None) -> int:
    log("bootstrap start on %s (PC=%s, content=%s)" % (os.uname().nodename if hasattr(os, "uname") else "?", PC_BASE, CONTENT))

    # 1. GPU check
    if os.environ.get("RVC_SKIP_GPU_CHECK") != "1":
        if not shutil.which("nvidia-smi"):
            raise SystemExit("NO GPU")
        r = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
                           capture_output=True, text=True)
        gpu = (r.stdout or "").strip()
        log("GPU: " + (gpu or "?"))
    else:
        log("GPU check skipped (RVC_SKIP_GPU_CHECK=1)")

    # 2. deps
    if os.environ.get("RVC_SKIP_PIP") != "1":
        install_deps()

    # 3. base models + boot voice
    if not ensure_base_models():
        raise SystemExit("base models missing: download them in the Install tab (cloud-pack/voice) "
                         "or check the PC file server on %s" % PC_BASE)

    voice = BOOT_VOICE or _registry_default()
    if not voice:
        # pick any voice already present on the runtime (idempotent re-run)
        local = _local_voice_ids()
        voice = local[0] if local else ""
    if not voice:
        raise SystemExit("voice id is not set: RVC_BOOT_VOICE is empty and no voices on the runtime")
    if not ensure_voice(voice):
        raise SystemExit("voice files missing: %s" % voice)

    # 4. generic registry
    seed_registry(voice)

    # 5. start server
    if os.environ.get("RVC_SKIP_SERVER") == "1":
        log("server start skipped (RVC_SKIP_SERVER=1)")
        return 0
    start_server(voice)
    flag = CONTENT / "rvc_ready.flag"
    flag.write_text("ok", encoding="utf-8")
    log("READY")
    return 0


if __name__ == "__main__":
    sys.exit(main())
