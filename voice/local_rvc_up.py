# -*- coding: utf-8 -*-
"""Start the RVC streaming server LOCALLY on this PC (port 8767).

Used as a fallback when Google Colab T4 capacity is unavailable, or as the
fast path: the same voice model (titan_medium, 216 epochs, 48 kHz) runs on the
local NVIDIA GPU and streams through HTTP to client_rvc.py.

Voices live in `rvc-cloud/voices/<id>/` (migrated from cloud-pack/voice on
first run); shared base models in `cloud-pack/voice/`.

Environment:
  RVC_VOICE       voice id to load (default: "default" = registry default)
  RVC_LOCAL_PORT  server port (default 8767)
  RVC_PITCH       semitones (default 12)
  RVC_INDEX_RATE  feature-index blend (default 1.0)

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
VOICES = os.path.join(HERE, "voices")
VOICE = os.path.join(WS, "cloud-pack", "voice")
SERVER = os.path.join(HERE, "server_streaming.py")
LOGS = os.path.join(HERE, "logs")
os.makedirs(LOGS, exist_ok=True)
LOG = os.path.join(LOGS, "local_server.log")
PORT = int(os.environ.get("RVC_LOCAL_PORT", "8767"))
# Mimicore calibration for this voice: user's voice ~110-120 Hz, trained voice
# median 248.8 Hz -> +12 semitones; best timbre match with the full index.
DEFAULT_PITCH = float(os.environ.get("RVC_PITCH", "12"))
DEFAULT_INDEX_RATE = float(os.environ.get("RVC_INDEX_RATE", "1.0"))
WANT_VOICE = (os.environ.get("RVC_VOICE") or os.environ.get("RVC_BOOT_VOICE") or "default").strip() or "default"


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


def ensure_voice(port: int) -> None:
    """If a healthy server runs a different voice than requested, switch it."""
    if WANT_VOICE in ("", "default"):
        return
    info = _get("http://127.0.0.1:%d/health" % port)
    if not info or not info.get("ready"):
        return
    cur = info.get("voice")
    if cur == WANT_VOICE:
        print("local server already on voice=%s" % cur, flush=True)
        return
    try:
        req = urllib.request.Request(
            "http://127.0.0.1:%d/voice?id=%s" % (port, urllib.parse.quote(WANT_VOICE)),
            data=b"", method="POST", headers={"Content-Length": "0"})
        with urllib.request.urlopen(req, timeout=180) as r:
            res = json.loads(r.read().decode("utf-8", "replace"))
        if res.get("ok"):
            print("switched local server voice -> %s" % res.get("voice"), flush=True)
    except Exception as exc:  # noqa: BLE001
        print("WARN: could not switch local server to %s: %r" % (WANT_VOICE, exc), flush=True)


def main() -> int:
    migrate_voices()
    if not os.path.isdir(VOICES) or not any(
            os.path.isfile(os.path.join(VOICES, d, "voice.onnx")) for d in os.listdir(VOICES) if os.path.isdir(os.path.join(VOICES, d))):
        print("ERROR: no voices in %s (run voices.py or check cloud-pack/voice)" % VOICES, flush=True)
        return 1

    if healthy(PORT):
        ensure_voice(PORT)
        print("READY: http://127.0.0.1:%d" % PORT)
        return 0
    if not port_free(PORT):
        if server_alive(PORT):
            # another server instance is starting/loading on this port
            t0 = time.time()
            while time.time() - t0 < 180:
                if healthy(PORT):
                    ensure_voice(PORT)
                    print("READY: http://127.0.0.1:%d" % PORT)
                    return 0
                time.sleep(1.5)
        print("ERROR: port %d is busy" % PORT)
        return 1

    env = dict(os.environ)
    # onnxruntime-gpu on Windows needs the CUDA/cuDNN DLLs bundled with torch
    torch_lib = None
    try:
        import torch  # noqa: F401
        torch_lib = os.path.join(os.path.dirname(torch.__file__), "lib")
    except Exception:  # noqa: BLE001
        pass
    if torch_lib and os.path.isdir(torch_lib):
        env["PATH"] = torch_lib + os.pathsep + env.get("PATH", "")

    out = open(LOG, "w", encoding="utf-8", errors="replace")
    creation = 0
    if os.name == "nt":
        creation = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    proc = subprocess.Popen(
        [sys.executable, "-u", SERVER, "--port", str(PORT),
         "--voices-dir", VOICES, "--models-dir", VOICE, "--voice", WANT_VOICE,
         "--block", "0.5", "--context", "0.32", "--fade", "0.03",
         "--pitch", str(DEFAULT_PITCH), "--index-rate", str(DEFAULT_INDEX_RATE),
         "--index-device", "auto"],
        cwd=HERE, stdout=out, stderr=subprocess.STDOUT, env=env,
        creationflags=creation)
    print("local server pid %d, loading voice %r..." % (proc.pid, WANT_VOICE), flush=True)

    t0 = time.time()
    while time.time() - t0 < 240:
        info = _get("http://127.0.0.1:%d/health" % PORT)
        if info and info.get("ready"):
            ensure_voice(PORT)
            print("READY: http://127.0.0.1:%d (voice=%s)" % (PORT, info.get("voice")), flush=True)
            return 0
        if proc.poll() is not None:
            break
        time.sleep(1.5)
    try:
        tail = open(LOG, encoding="utf-8", errors="replace").read()[-1500:]
    except Exception:  # noqa: BLE001
        tail = ""
    print("ERROR: local server did not start\n" + tail, flush=True)
    return 1


if __name__ == "__main__":
    sys.exit(main())
