# -*- coding: utf-8 -*-
"""Start the RVC streaming server LOCALLY on this PC (port 8767) — cross-platform.

Used as a fallback when Google Colab T4 capacity is unavailable, or as the
fast path: the same voice model (RVC v2, 48 kHz) runs on the local GPU (or CPU)
and streams through HTTP to client_rvc.py / the Rust client.

Voices live in ``voice/voices/<id>/`` (env ``VL_VOICES_DIR`` / ``RVC_VOICES_DIR``;
migrated from cloud-pack/voice on first run); shared base models live in
``cloud-pack/voice/`` (env ``VL_MODELS_DIR`` / ``RVC_MODELS_DIR``).

Environment:
  RVC_VOICE       voice id to load (default: registry default / RVC_BOOT_VOICE)
  RVC_LOCAL_PORT  server port (default 8767)
  RVC_PITCH       semitones (default 12)
  RVC_INDEX_RATE  feature-index blend (default 1.0)
  RVC_SKIP_SERVER=1  only validate models/voices, do not start the server (tests)

Prints READY: http://127.0.0.1:<port> on success.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
WS = os.path.dirname(HERE)
VOICES = os.environ.get("VL_VOICES_DIR") or os.environ.get("RVC_VOICES_DIR") or os.path.join(HERE, "voices")
VOICE = os.environ.get("VL_MODELS_DIR") or os.environ.get("RVC_MODELS_DIR") or os.path.join(WS, "cloud-pack", "voice")
SERVER = os.path.join(HERE, "server_streaming.py")
LOGS = os.path.join(HERE, "logs")
os.makedirs(LOGS, exist_ok=True)
LOG = os.path.join(LOGS, "local_server.log")
PORT = int(os.environ.get("RVC_LOCAL_PORT", "8767"))
# Default calibration for RVC v2 voices: +12 semitones, full feature index.
DEFAULT_PITCH = float(os.environ.get("RVC_PITCH", "12"))
DEFAULT_INDEX_RATE = float(os.environ.get("RVC_INDEX_RATE", "1.0"))
# ONNX Runtime intra-op threads (0 = auto: min(cpu_count, 8) inside rvc_onnx).
# Local PC: use all available cores up to 8 so inference is as fast as the
# GPU/DML path allows and the CPU fallback does not crawl.  Override RVC_THREADS.
THREADS = int(os.environ.get("RVC_THREADS", "0") or 0)
# Warmup seconds at startup: one dummy chunk warms the ONNX kernels/DML
# shaders so the first real chunk is fast (measured: ~1-8 s on cold DML).
WARMUP_SEC = float(os.environ.get("RVC_WARMUP_SEC", "0.8"))


def _get(url: str, timeout: float = 3.0) -> dict | None:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return None


def healthy(port: int) -> bool:
    info = _get("http://127.0.0.1:%d/health" % port)
    return bool(info and info.get("ready"))


def port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


def _registry_default() -> str:
    try:
        # utf-8-sig tolerates a BOM written by older builds / hand edits.
        with open(os.path.join(VOICES, "voices.json"), encoding="utf-8-sig") as f:
            reg = json.load(f)
        if isinstance(reg, dict):
            return str(reg.get("default") or "")
    except Exception:  # noqa: BLE001
        pass
    return ""


def _valid_voices() -> list[str]:
    out = []
    if os.path.isdir(VOICES):
        for n in sorted(os.listdir(VOICES)):
            d = os.path.join(VOICES, n)
            if os.path.isdir(d) and os.path.isfile(os.path.join(d, "voice.onnx")) \
                    and os.path.isfile(os.path.join(d, "index.npy")):
                out.append(n)
    return out


def resolve_voice() -> str:
    """Voice to load: RVC_VOICE -> RVC_BOOT_VOICE -> registry default -> first valid."""
    valid = _valid_voices()
    for cand in (os.environ.get("RVC_VOICE", ""), os.environ.get("RVC_BOOT_VOICE", ""),
                 _registry_default()):
        cand = (cand or "").strip()
        if cand and cand != "default" and cand in valid:
            return cand
    return valid[0] if valid else ""


def migrate_voices() -> None:
    """Seed voices/ from cloud-pack/voice if the library is empty."""
    try:
        sys.path.insert(0, HERE)
        import voices  # noqa: PLC0415

        voices.migrate_single_voice()
    except Exception as exc:  # noqa: BLE001
        print("WARN: voice migration failed: %r" % (exc,), flush=True)


def server_alive(port: int) -> bool:
    """True when /health answers (ready or still loading)."""
    return _get("http://127.0.0.1:%d/health" % port) is not None


def ensure_voice(port: int, want: str) -> None:
    """If a healthy server runs a different voice than requested, switch it.

    Bounded: POST /voice with RVC_SWITCH_TIMEOUT (default 45 s) and then wait
    (through /health, which reports ``switching``) until the new voice is live.
    A healthy server on the right voice is a no-op (fast start/stop cycles do
    not reload models).
    """
    if not want:
        return
    base = "http://127.0.0.1:%d" % port
    info = _get(base + "/health", timeout=6.0)
    if not info or not info.get("ready"):
        return
    cur = info.get("voice")
    if cur == want and not info.get("switching"):
        print("local server already on voice=%s" % cur, flush=True)
        return
    try:
        timeout = float(os.environ.get("RVC_SWITCH_TIMEOUT", "45") or 45)
    except ValueError:
        timeout = 45.0
    t0 = time.time()
    try:
        req = urllib.request.Request(
            base + "/voice?id=%s" % urllib.parse.quote(want),
            data=b"", method="POST", headers={"Content-Length": "0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            res = json.loads(r.read().decode("utf-8", "replace"))
        if res.get("ok"):
            print("switched local server voice -> %s in %.2fs" %
                  (res.get("voice"), time.time() - t0), flush=True)
        else:
            print("WARN: local server refused voice %s: %s" % (want, res.get("error")), flush=True)
            return
    except Exception as exc:  # noqa: BLE001
        print("WARN: could not switch local server to %s: %r" % (want, exc), flush=True)
        return
    # wait for /health to confirm (the server reports switching/switch_error)
    deadline = time.time() + timeout
    while time.time() < deadline:
        info = _get(base + "/health", timeout=6.0)
        if info and info.get("ready"):
            if info.get("voice") == want and not info.get("switching"):
                print("local server confirmed voice=%s (%.2fs)" % (want, time.time() - t0), flush=True)
                return
            if not info.get("switching") and info.get("voice") != want:
                print("WARN: local server stayed on voice=%s (%s)" %
                      (info.get("voice"), info.get("switch_error") or "?"), flush=True)
                return
        time.sleep(0.25)
    print("WARN: local server did not confirm voice %s within %.0fs" % (want, timeout), flush=True)


def _missing_base_models() -> list[str]:
    out = []
    for f in ("contentvec.onnx", "rmvpe.onnx", "mel_basis.npy"):
        p = os.path.join(VOICE, f)
        if not (os.path.isfile(p) and os.path.getsize(p) > 1000):
            out.append(f)
    return out


def main() -> int:
    migrate_voices()
    valid = _valid_voices()
    if not valid:
        print("ERROR: нет голосов в %s — установите голос во вкладке «Установка»" % VOICES, flush=True)
        return 1
    missing = _missing_base_models()
    if missing:
        print("ERROR: не установлены базовые модели RVC (%s) в %s — скачайте их во вкладке «Установка»"
              % (", ".join(missing), VOICE), flush=True)
        return 1
    want = resolve_voice()
    if not want:
        print("ERROR: не удалось выбрать голос (RVC_VOICE/реестр пусты)", flush=True)
        return 1
    print("local voice: %s (voices: %s)" % (want, ", ".join(valid)), flush=True)

    if healthy(PORT):
        ensure_voice(PORT, want)
        print("READY: http://127.0.0.1:%d" % PORT)
        return 0
    if not port_free(PORT):
        if server_alive(PORT):
            # another server instance is starting/loading on this port
            t0 = time.time()
            while time.time() - t0 < 180:
                if healthy(PORT):
                    ensure_voice(PORT, want)
                    print("READY: http://127.0.0.1:%d" % PORT)
                    return 0
                time.sleep(1.5)
        print("ERROR: port %d is busy" % PORT)
        return 1
    if os.environ.get("RVC_SKIP_SERVER") == "1":
        print("SKIP: RVC_SKIP_SERVER=1 (models + voice ok)", flush=True)
        return 0

    env = dict(os.environ)
    # Threads / warmup are passed explicitly so the server log shows them and
    # the env is inherited by the detached server (OMP threads for CPU fallback).
    env["RVC_THREADS"] = str(THREADS)
    env.setdefault("OMP_NUM_THREADS", str(THREADS or min(os.cpu_count() or 4, 8)))
    # onnxruntime-gpu needs the CUDA/cuDNN DLLs bundled with torch on Windows;
    # on POSIX LD_LIBRARY_PATH plays the same role (harmless if torch is absent).
    torch_lib = None
    try:
        import torch  # noqa: F401
        torch_lib = os.path.join(os.path.dirname(torch.__file__), "lib")
    except Exception:  # noqa: BLE001
        pass
    if torch_lib and os.path.isdir(torch_lib):
        if os.name == "nt":
            env["PATH"] = torch_lib + os.pathsep + env.get("PATH", "")
        else:
            env["LD_LIBRARY_PATH"] = torch_lib + os.pathsep + env.get("LD_LIBRARY_PATH", "")

    out = open(LOG, "w", encoding="utf-8", errors="replace")
    kw: dict = {}
    if os.name == "nt":
        # detached, no console window, own process group
        kw["creationflags"] = (subprocess.DETACHED_PROCESS
                               | subprocess.CREATE_NEW_PROCESS_GROUP
                               | getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        kw["start_new_session"] = True
    try:
        proc = subprocess.Popen(
            [sys.executable, "-u", SERVER, "--port", str(PORT),
             "--voices-dir", VOICES, "--models-dir", VOICE, "--voice", want,
             "--block", "0.5", "--context", "0.32", "--fade", "0.03",
             "--pitch", str(DEFAULT_PITCH), "--index-rate", str(DEFAULT_INDEX_RATE),
             "--index-device", "auto", "--threads", str(THREADS)],
            cwd=HERE, stdout=out, stderr=subprocess.STDOUT, env=env, **kw)
    except Exception as exc:  # noqa: BLE001
        print("ERROR: could not launch local server: %r" % (exc,), flush=True)
        return 1
    print("local server pid %d, loading voice %r..." % (proc.pid, want), flush=True)

    t0 = time.time()
    while time.time() - t0 < 240:
        info = _get("http://127.0.0.1:%d/health" % PORT)
        if info and info.get("ready"):
            ensure_voice(PORT, want)
            final = _get("http://127.0.0.1:%d/health" % PORT) or info
            if final.get("voice") != want and not final.get("switching"):
                print("WARN: local server ready on voice=%r (wanted %r); continuing" %
                      (final.get("voice"), want), flush=True)
            print("READY: http://127.0.0.1:%d (voice=%s providers=%s)" %
                  (PORT, final.get("voice"), ",".join(final.get("providers") or [])), flush=True)
            return 0
        if proc.poll() is not None:
            break
        time.sleep(0.5)
    try:
        tail = open(LOG, encoding="utf-8", errors="replace").read()[-1500:]
    except Exception:  # noqa: BLE001
        tail = ""
    print("ERROR: local server did not start\n" + tail, flush=True)
    return 1


if __name__ == "__main__":
    sys.exit(main())
