# -*- coding: utf-8 -*-
"""Ensure the AI Face Swap service runs in the SAME Colab T4 runtime as RVC.

Run on the runtime (via colab exec) after the RVC server is up:

    python /content/fs_bootstrap.py [--pull-models] [--enhancer]

What it does:
  1. Makes sure /content/faceswap/{fs_service.py,dlc_look.py,blending.py} exist
     (pulls them from the PC over the reverse tunnel 127.0.0.1:19000 if not).
  2. Optionally pulls the face models from the PC (inswapper_128.onnx,
     buffalo_l.zip -> buffalo_l/, and gfpgan-1024.onnx when --enhancer).
     Without --pull-models it only starts the service when models are already
     present; fs_service reports "needs models" otherwise and the PC backend
     pulls them later.
  3. Starts fs_service.py detached on 127.0.0.1:8766 with
     --root /content/faceswap --models /content/faceswap/models
     --pc-base http://127.0.0.1:19000 --rvc-health http://127.0.0.1:8765/health
     and waits until /health answers.
  4. Prints FS_READY (or FS_NEEDS_MODELS / FS_FAILED) so the launcher can
     decide what to do next.

Idempotent: a healthy service is reused; a stale/broken one is restarted.
The RVC server (server_streaming.py) auto-detects port 8766 and proxies /fs/*.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request

ROOT = "/content/faceswap"
MODELS = ROOT + "/models"
WORK = ROOT + "/work"
OUT = ROOT + "/out"
PC_BASE = "http://127.0.0.1:19000"
RVC_HEALTH = "http://127.0.0.1:8765/health"
PORT = 8766
LOG = "/content/fs-service.log"

SOURCES = (
    ("faceswap/fs_service.py", ROOT + "/fs_service.py", 1000),
    ("faceswap/dlc_look.py", ROOT + "/dlc_look.py", 5000),
    ("faceswap/blending.py", ROOT + "/blending.py", 5000),
)
MODEL_FILES = (
    ("inswapper_128.onnx", MODELS + "/inswapper_128.onnx", 554253681),
    ("buffalo_l.zip", WORK + "/buffalo_l.zip", 288621354),
    ("gfpgan-1024.onnx", MODELS + "/gfpgan-1024.onnx", 365875079),
)


def log(msg: str) -> None:
    line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def http_json(url: str, timeout: float = 3.0):
    try:
        req = urllib.request.Request(url, headers={"Connection": "close"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return None


def fs_health():
    return http_json("http://127.0.0.1:%d/health" % PORT, timeout=2.0)


def pull(rel: str, dst: str, want: int, timeout: int = 600) -> bool:
    """Pull a file from the PC static server (19000) into the runtime."""
    if os.path.isfile(dst) and (want <= 0 or os.path.getsize(dst) == want):
        return True
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = dst + ".part"
    url = PC_BASE + "/" + "/".join(urllib.parse.quote(p) for p in rel.split("/"))
    for attempt in range(1, 4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r, open(tmp, "wb") as f:
                while True:
                    b = r.read(1 << 20)
                    if not b:
                        break
                    f.write(b)
            sz = os.path.getsize(tmp)
            if want > 0 and sz != want:
                raise IOError("size %d != %d" % (sz, want))
            os.replace(tmp, dst)
            log("pulled %s (%d bytes)" % (rel, sz))
            return True
        except Exception as exc:  # noqa: BLE001
            log("pull %s failed (attempt %d): %r" % (rel, attempt, exc))
            try:
                os.remove(tmp)
            except OSError:
                pass
            time.sleep(2)
    return False


import urllib.parse  # noqa: E402  (used by pull)


def ensure_sources() -> bool:
    ok = True
    for rel, dst, min_size in SOURCES:
        if os.path.isfile(dst) and os.path.getsize(dst) >= min_size:
            continue
        if not pull(rel, dst, 0):
            log("missing %s on PC (19000)" % rel)
            ok = False
    return ok


def models_state():
    swapper = os.path.isfile(MODELS + "/inswapper_128.onnx")
    bdir = MODELS + "/buffalo_l"
    buffalo = os.path.isfile(bdir + "/det_10g.onnx") and os.path.isfile(bdir + "/w600k_r50.onnx")
    enh = os.path.isfile(MODELS + "/gfpgan-1024.onnx")
    return {"inswapper": swapper, "buffalo": buffalo, "gfpgan": enh}


def ensure_models(enhancer: bool) -> bool:
    """Pull inswapper + buffalo_l (+ gfpgan when enhancer). Returns True if ready."""
    st = models_state()
    if not st["inswapper"]:
        if not pull("faceswap/models/inswapper_128.onnx", MODELS + "/inswapper_128.onnx", 554253681):
            return False
    if not st["buffalo"]:
        z = WORK + "/buffalo_l.zip"
        if not pull("faceswap/models/buffalo_l.zip", z, 288621354):
            return False
        try:
            import zipfile
            bdir = MODELS + "/buffalo_l"
            os.makedirs(bdir, exist_ok=True)
            with zipfile.ZipFile(z) as zf:
                zf.extractall(bdir)
            # some archives contain a nested buffalo_l/ folder
            if not os.path.isfile(bdir + "/det_10g.onnx"):
                for name in os.listdir(bdir):
                    sub = os.path.join(bdir, name)
                    if os.path.isdir(sub) and os.path.isfile(os.path.join(sub, "det_10g.onnx")):
                        for fn in os.listdir(sub):
                            shutil.move(os.path.join(sub, fn), os.path.join(bdir, fn))
                        shutil.rmtree(sub, ignore_errors=True)
                        break
            if not os.path.isfile(bdir + "/det_10g.onnx"):
                log("buffalo_l archive did not contain det_10g.onnx")
                return False
            log("buffalo_l extracted: %s" % ", ".join(sorted(os.listdir(bdir))))
        except Exception as exc:  # noqa: BLE001
            log("buffalo_l extract failed: %r" % (exc,))
            return False
    if enhancer and not os.path.isfile(MODELS + "/gfpgan-1024.onnx"):
        if not pull("faceswap/models/gfpgan-1024.onnx", MODELS + "/gfpgan-1024.onnx", 365875079):
            log("gfpgan not available (continuing without enhancer)")
    return True


def start_service(enhancer: bool = False) -> bool:
    """Start fs_service.py detached and wait for /health."""
    for d in (MODELS, WORK, OUT):
        os.makedirs(d, exist_ok=True)
    env = dict(os.environ, PYTHONUNBUFFERED="1")
    cmd = [
        sys.executable, "-u", ROOT + "/fs_service.py",
        "--host", "127.0.0.1", "--port", str(PORT),
        "--root", ROOT, "--models", MODELS,
        "--pc-base", PC_BASE, "--rvc-health", RVC_HEALTH,
    ]
    with open(LOG, "a", encoding="utf-8") as lf:
        lf.write("\n=== starting fs_service %s ===\n" % time.strftime("%H:%M:%S"))
        lf.flush()
        p = subprocess.Popen(cmd, cwd=ROOT, stdout=lf, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, env=env, start_new_session=True)
    log("fs_service pid %d" % p.pid)
    t0 = time.time()
    while time.time() - t0 < 30:
        time.sleep(1.0)
        st = fs_health()
        if st and st.get("ok"):
            log("fs_service healthy after %.0fs (providers=%s)" % (time.time() - t0, st.get("providers")))
            return True
        if p.poll() is not None:
            log("fs_service exited rc=%s:\n%s" % (p.returncode, tail_log()))
            return False
    log("fs_service did not answer /health in 30s:\n%s" % tail_log())
    return False


def tail_log(n: int = 2000) -> str:
    try:
        with open(LOG, encoding="utf-8", errors="replace") as f:
            return f.read()[-n:]
    except Exception:
        return ""


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pull-models", action="store_true")
    ap.add_argument("--enhancer", action="store_true")
    ap.add_argument("--load", action="store_true", help="also preload the models into GPU")
    a = ap.parse_args(argv)

    if not ensure_sources():
        print("FS_FAILED missing fs_service sources", flush=True)
        return 1
    st = models_state()
    log("sources ok; models: %s" % st)
    if a.pull_models or (st["inswapper"] and st["buffalo"]):
        if not ensure_models(a.enhancer):
            print("FS_NEEDS_MODELS", flush=True)
            return 2
    # Restart a running service if its script changed, else reuse.
    cur = fs_health()
    if cur and cur.get("ok"):
        if cur.get("ready") or cur.get("loaded"):
            print("FS_READY", flush=True)
            return 0
        if a.load or a.enhancer:
            try:
                body = json.dumps({"enhancer": bool(a.enhancer)}).encode("utf-8")
                req = urllib.request.Request("http://127.0.0.1:%d/load" % PORT, data=body,
                                             headers={"Content-Type": "application/json"}, method="POST")
                urllib.request.urlopen(req, timeout=5)
            except Exception:
                pass
        print("FS_STARTED", flush=True)
        return 0
    if not start_service(a.enhancer):
        print("FS_FAILED start", flush=True)
        return 1
    # Kick model load only when asked; otherwise stay idle until the first job.
    if a.load or a.enhancer:
        try:
            body = json.dumps({"enhancer": bool(a.enhancer)}).encode("utf-8")
            req = urllib.request.Request("http://127.0.0.1:%d/load" % PORT, data=body,
                                         headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=10)
        except Exception as exc:  # noqa: BLE001
            log("/load request failed: %r" % (exc,))
    print("FS_STARTED", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
