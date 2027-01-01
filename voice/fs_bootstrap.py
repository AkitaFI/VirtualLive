# -*- coding: utf-8 -*-
"""Ensure the AI Face Swap service runs in the SAME Colab T4 runtime as RVC.

Run on the runtime (via colab exec) after the RVC server is up:

    python /content/fs_bootstrap.py [--pull-models] [--enhancer]

What it does:
  1. Makes sure /content/faceswap/{fs_service.py,dlc_look.py,blending.py,
     dlc_bridge.py} exist (pulls them from the PC over the reverse tunnel
     127.0.0.1:19000 if not; a newer PC copy is pulled too).
  1b. Pulls faceswap/dlc_bundle.zip from the PC (19000) and extracts it into
     /content/faceswap/ when dlc_bridge.py or dlc/modules/... are missing (or
     the PC zip differs), giving fs_service the real Deep-Live-Cam pipeline
     (dlc_bridge.py + dlc/modules/**).  When the bundle cannot be obtained it
     prints FS_DLC_BUNDLE_MISSING and continues: fs_service degrades to the
     legacy dlc_look path.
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
BUNDLE_NAME = "dlc_bundle.zip"
BUNDLE_ZIP = ROOT + "/" + BUNDLE_NAME
# Downloaded copy of the zip; compared with the pushed/extracted one by stamp
# (size + sha256[:16]) so a changed bundle is re-extracted without relying on
# PC timestamps.  The bootstrap may also pull dlc_bundle.zip straight from the
# PC 19000 when it is not on the runtime yet.
BUNDLE_PC_ZIP = ROOT + "/.dlc_bundle_pc.zip"
BUNDLE_STAMP = ROOT + "/.dlc_bundle.stamp"
DLC_APPLIED_STAMP = ROOT + "/.dlc_applied.stamp"
DLC_REQUIRED_FILES = (
    "dlc_bridge.py",
    "dlc/__init__.py",
    "dlc/modules/__init__.py",
    "dlc/modules/face_analyser.py",
    "dlc/modules/processors/frame/face_swapper.py",
)

SOURCES = (
    ("faceswap/fs_service.py", ROOT + "/fs_service.py", 20000),
    ("faceswap/dlc_look.py", ROOT + "/dlc_look.py", 5000),
    ("faceswap/blending.py", ROOT + "/blending.py", 5000),
    ("faceswap/dlc_bridge.py", ROOT + "/dlc_bridge.py", 5000),
)
# Pulled when available, but its absence must never stop the legacy dlc_look
# service from starting (the bundle above also ships dlc_bridge.py).
OPTIONAL_SOURCES = ("faceswap/dlc_bridge.py",)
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


def pull(rel: str, dst: str, want: int, timeout: int = 600, skip_existing: bool = True) -> bool:
    """Pull a file from the PC static server (19000) into the runtime."""
    if skip_existing and os.path.isfile(dst) and (want <= 0 or os.path.getsize(dst) == want):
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


import email.utils  # noqa: E402  (used by _remote_info)
import urllib.parse  # noqa: E402  (used by pull)


def _pc_url(rel: str) -> str:
    return PC_BASE + "/" + "/".join(urllib.parse.quote(p) for p in rel.split("/"))


def _remote_info(rel: str, timeout: float = 8.0):
    """(size, mtime) of a file on the PC static server (HEAD); (0, 0.0) if absent."""
    try:
        req = urllib.request.Request(_pc_url(rel), method="HEAD",
                                     headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            size = int(r.headers.get("Content-Length") or 0)
            ts = 0.0
            lm = r.headers.get("Last-Modified")
            if lm:
                try:
                    ts = email.utils.parsedate_to_datetime(lm).timestamp()
                except Exception:  # noqa: BLE001
                    ts = 0.0
            return size, ts
    except Exception:  # noqa: BLE001
        return 0, 0.0


_SOURCE_CHANGED = False


def ensure_sources() -> bool:
    """Make sure the face-swap scripts on the runtime are current.

    Pulls a source when it is missing/truncated, when the PC copy has a
    different size, or when the PC copy is newer (so a runtime that already had
    an older fs_service.py still gets the DLC-enabled one).  ``dlc_bridge.py``
    is optional here: when it is absent, the bundle below may still provide it
    and fs_service degrades to the legacy dlc_look path.
    """
    global _SOURCE_CHANGED
    ok = True
    for rel, dst, min_size in SOURCES:
        optional = rel in OPTIONAL_SOURCES
        local_ok = os.path.isfile(dst) and os.path.getsize(dst) >= min_size
        if local_ok:
            rsize, rmt = _remote_info(rel)
            lsize = os.path.getsize(dst)
            if rsize and (rsize != lsize or (rmt and rmt > os.path.getmtime(dst) + 2)):
                log("source %s changed on PC (%d -> %d bytes) — re-pulling" % (rel, lsize, rsize))
                if pull(rel, dst, rsize, skip_existing=False):
                    _SOURCE_CHANGED = True
                else:
                    log("WARN: не удалось обновить %s (оставляю локальную копию)" % rel)
            continue
        if pull(rel, dst, 0, skip_existing=False):
            _SOURCE_CHANGED = True
            continue
        if optional:
            log("WARN: необязательный исходник %s не найден на ПК (19000)" % rel)
            continue
        log("missing %s on PC (19000)" % rel)
        ok = False
    return ok


def _bundle_required_present() -> list[str]:
    """Required bundle files that are currently missing under ROOT."""
    return [rel for rel in DLC_REQUIRED_FILES if not os.path.isfile(os.path.join(ROOT, rel))]


def _valid_bundle_members(names) -> bool:
    """Zip-slip guard: only dlc_bridge.py and dlc/** entries are allowed."""
    for raw in names:
        name = str(raw).replace("\\", "/")
        if not name or name.startswith("/") or ".." in name.split("/"):
            return False
        if not (name == "dlc_bridge.py" or name.startswith("dlc/")):
            return False
    return True


def _extract_dlc_bundle(zip_path: str) -> bool:
    """Extract dlc_bundle.zip into ROOT atomically (staging dir + replace)."""
    import zipfile

    stage = os.path.join(ROOT, ".dlc_bundle_stage")
    shutil.rmtree(stage, ignore_errors=True)
    os.makedirs(stage, exist_ok=True)
    try:
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
            if not names or not _valid_bundle_members(names):
                log("dlc bundle: недопустимые пути в архиве — пропускаю")
                return False
            zf.extractall(stage)
        staged_ok = [rel for rel in DLC_REQUIRED_FILES if not os.path.isfile(os.path.join(stage, rel))]
        if staged_ok:
            log("dlc bundle: в архиве нет %s — пропускаю" % ", ".join(staged_ok))
            return False
        # Replace dlc/ as a whole (drops stale modules from older bundles) and
        # move dlc_bridge.py into place.  Run only before fs_service starts (or
        # while restarting it), so no process is importing from dlc/ right now.
        old_dlc = os.path.join(ROOT, "dlc")
        old_bak = os.path.join(ROOT, ".dlc_bundle_old")
        shutil.rmtree(old_bak, ignore_errors=True)
        if os.path.isdir(old_dlc):
            os.replace(old_dlc, old_bak)
        try:
            os.replace(os.path.join(stage, "dlc"), old_dlc)
        except Exception:
            if os.path.isdir(old_bak) and not os.path.isdir(old_dlc):
                os.replace(old_bak, old_dlc)
            raise
        src_bridge = os.path.join(stage, "dlc_bridge.py")
        dst_bridge = os.path.join(ROOT, "dlc_bridge.py")
        if os.path.isfile(src_bridge):
            tmp = dst_bridge + ".tmp"
            shutil.copy2(src_bridge, tmp)
            os.replace(tmp, dst_bridge)
        shutil.rmtree(old_bak, ignore_errors=True)
        # Drop bytecode caches compiled from an older bundle.
        for p in (os.path.join(ROOT, "dlc"), os.path.join(ROOT, "__pycache__")):
            if os.path.isdir(p):
                for dirpath, dirnames, _files in os.walk(p):
                    for d in list(dirnames):
                        if d == "__pycache__":
                            shutil.rmtree(os.path.join(dirpath, d), ignore_errors=True)
                            dirnames.remove(d)
                if p.endswith("__pycache__"):
                    shutil.rmtree(p, ignore_errors=True)
        return True
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def _bundle_stamp(path: str = "") -> str:
    """Stamp of a zip: size + sha256[:16] (must match colab_runtime)."""
    import hashlib
    try:
        with open(path or BUNDLE_ZIP, "rb") as f:
            h = hashlib.sha256(f.read()).hexdigest()[:16]
        return "%d:%s" % (os.path.getsize(path or BUNDLE_ZIP), h)
    except OSError:
        return ""


def ensure_dlc_bundle() -> tuple[bool, bool]:
    """Make the DLC pipeline available under ROOT.

    Sources of the zip, in order:
      1. /content/faceswap/dlc_bundle.zip (pushed by colab_runtime/_push_runtime),
      2. the PC static server 19000 (pulled here when the push did not happen).
    The zip is extracted when dlc_bridge.py or dlc/modules/... are missing or
    when its stamp (size + sha256) differs from the extracted one.  Returns
    (available, changed).  Never raises: on failure it logs/prints
    FS_DLC_BUNDLE_MISSING and the caller continues with the legacy dlc_look
    service.
    """
    try:
        have = not _bundle_required_present()
        zip_path = BUNDLE_ZIP if (os.path.isfile(BUNDLE_ZIP) and os.path.getsize(BUNDLE_ZIP) > 0) else ""
        if not zip_path and have:
            # Files are already there (e.g. attended boot); still check the PC
            # for a newer bundle so DLC updates land on reused runtimes.
            if pull("faceswap/" + BUNDLE_NAME, BUNDLE_PC_ZIP, 0, timeout=300, skip_existing=False):
                old = ""
                try:
                    with open(BUNDLE_STAMP, encoding="utf-8") as f:
                        old = f.read().strip()
                except OSError:
                    old = ""
                if old and _bundle_stamp(BUNDLE_PC_ZIP) == old:
                    log("dlc bundle: DLC-файлы на месте, обновлений нет")
                    return True, False
                zip_path = BUNDLE_PC_ZIP
            else:
                log("dlc bundle: PC-архив недоступен, но DLC-файлы уже на месте (%s)" % ROOT)
                return True, False
        if not zip_path:
            if pull("faceswap/" + BUNDLE_NAME, BUNDLE_PC_ZIP, 0, timeout=300, skip_existing=False):
                zip_path = BUNDLE_PC_ZIP
        if not zip_path:
            log("dlc bundle: %s отсутствует на рантайме и не скачан с ПК (19000) — legacy dlc_look"
                % BUNDLE_NAME)
            print("FS_DLC_BUNDLE_MISSING", flush=True)
            return False, False
        stamp = _bundle_stamp(zip_path)
        old_stamp = ""
        try:
            with open(BUNDLE_STAMP, encoding="utf-8") as f:
                old_stamp = f.read().strip()
        except OSError:
            old_stamp = ""
        if have and stamp and stamp == old_stamp:
            log("dlc bundle: DLC-файлы на месте (dlc_bridge.py + dlc/modules)")
            return True, False
        if not _extract_dlc_bundle(zip_path):
            print("FS_DLC_BUNDLE_MISSING", flush=True)
            return have, False
        missing = _bundle_required_present()
        swapper = os.path.join(ROOT, "dlc/modules/processors/frame/face_swapper.py")
        if missing or not os.path.isfile(swapper):
            log("dlc bundle: после распаковки отсутствуют %s" %
                (", ".join(missing) or "dlc/modules/processors/frame/face_swapper.py"))
            print("FS_DLC_BUNDLE_MISSING", flush=True)
            return False, True
        try:
            with open(BUNDLE_STAMP, "w", encoding="utf-8") as f:
                f.write(stamp)
        except OSError:
            pass
        _mark_dlc_restart_needed()
        log("dlc bundle: распакован в %s; dlc_bridge.py + dlc/modules на месте "
            "(processors/frame/face_swapper.py проверен)" % ROOT)
        return True, True
    except Exception as exc:  # noqa: BLE001
        log("dlc bundle: ошибка (%r) — продолжаю в legacy-режиме dlc_look" % (exc,))
        print("FS_DLC_BUNDLE_MISSING", flush=True)
        return False, False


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
                root_b = os.path.abspath(bdir)
                for info in zf.infolist():
                    name = info.filename.replace("\\", "/")
                    if name.startswith("/") or ".." in name.split("/"):
                        raise ValueError("unsafe path in buffalo_l.zip: %s" % info.filename)
                    target = os.path.abspath(os.path.join(root_b, name))
                    if not (target == root_b or target.startswith(root_b + os.sep)):
                        raise ValueError("unsafe path in buffalo_l.zip: %s" % info.filename)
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


def _service_pid() -> int:
    """PID of the running fs_service started by this script (pidfile)."""
    try:
        with open(ROOT + "/fs_service.pid", encoding="utf-8") as f:
            return int(f.read().strip())
    except Exception:  # noqa: BLE001
        return 0


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import subprocess as _sp
            r = _sp.run(["tasklist", "/FI", "PID eq %d" % pid, "/NH"],
                        capture_output=True, text=True, timeout=10)
            return str(pid) in (r.stdout or "")
        except Exception:  # noqa: BLE001
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _stop_service() -> bool:
    """Stop a running fs_service (pidfile, else /proc scan) before restarting."""
    import signal as _signal

    pids = []
    pid = _service_pid()
    if pid > 0 and _pid_alive(pid):
        pids.append(pid)
    if not pids and os.path.isdir("/proc"):
        # Older runtimes did not write a pidfile: find `fs_service.py` under ROOT.
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            try:
                with open("/proc/%s/cmdline" % name, "rb") as f:
                    cmd = f.read().decode("utf-8", "replace")
            except OSError:
                continue
            if "fs_service.py" in cmd and ROOT in cmd and int(name) != os.getpid():
                pids.append(int(name))
    if not pids:
        return False
    for p in pids:
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(p)],
                               capture_output=True, timeout=20)
            else:
                os.kill(p, _signal.SIGTERM)
        except Exception:  # noqa: BLE001
            pass
    t0 = time.time()
    while time.time() - t0 < 8:
        if not any(_pid_alive(p) for p in pids):
            break
        time.sleep(0.5)
    for p in pids:
        if _pid_alive(p):
            try:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(p)],
                                   capture_output=True, timeout=20)
                else:
                    os.kill(p, _signal.SIGKILL)
            except Exception:  # noqa: BLE001
                pass
    try:
        os.remove(ROOT + "/fs_service.pid")
    except OSError:
        pass
    log("fs_service stopped (pid %s)" % ",".join(str(p) for p in pids))
    return True


DLC_APPLIED_STAMP = ROOT + "/.dlc_applied.stamp"


def _dlc_applied() -> bool:
    """True when a running fs_service was (re)started with the DLC bundle.

    Written after start_service() succeeds with the bundle available; removed
    when the bundle is extracted/changed, so a pre-bundle process left running
    by an older bootstrap gets restarted once to pick up dlc_bridge.py.
    """
    try:
        with open(DLC_APPLIED_STAMP, encoding="utf-8") as f:
            val = f.read().strip()
    except OSError:
        return False
    try:
        with open(BUNDLE_STAMP, encoding="utf-8") as f:
            return val == f.read().strip() and bool(val)
    except OSError:
        return False


def _mark_dlc_applied() -> None:
    try:
        with open(BUNDLE_STAMP, encoding="utf-8") as f:
            val = f.read().strip()
        if val:
            with open(DLC_APPLIED_STAMP, "w", encoding="utf-8") as f:
                f.write(val)
    except OSError:
        pass


def _mark_dlc_restart_needed() -> None:
    try:
        os.remove(DLC_APPLIED_STAMP)
    except OSError:
        pass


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
    try:
        with open(ROOT + "/fs_service.pid", "w", encoding="utf-8") as f:
            f.write(str(p.pid))
    except OSError:
        pass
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
    # Optional Deep-Live-Cam bundle (dlc_bridge.py + dlc/modules/**): extracted
    # before the service starts/restarts.  When unavailable we print
    # FS_DLC_BUNDLE_MISSING and continue in legacy dlc_look mode.
    dlc_ok, dlc_changed = ensure_dlc_bundle()
    if dlc_ok:
        log("DLC pipeline: доступен (dlc_bridge.py + dlc/modules)")
    else:
        log("WARN: DLC pipeline недоступен — fs_service стартует в legacy-режиме dlc_look")
    if a.pull_models or (st["inswapper"] and st["buffalo"]):
        if not ensure_models(a.enhancer):
            print("FS_NEEDS_MODELS", flush=True)
            return 2
    # Restart a running service if the DLC bundle just changed or if it is
    # still running without the DLC pipeline (legacy process from before the
    # bundle was extracted), else reuse.
    cur = fs_health()
    if cur and cur.get("ok"):
        need_restart = _SOURCE_CHANGED or (dlc_ok and (dlc_changed or not _dlc_applied()))
        if need_restart and not cur.get("loading"):
            log("перезапускаю fs_service, чтобы применить обновлённые скрипты/DLC bundle")
            _stop_service()
            cur = fs_health()
        if cur and cur.get("ok"):
            if cur.get("ready") or cur.get("loaded"):
                if dlc_ok:
                    _mark_dlc_applied()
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
            if dlc_ok:
                _mark_dlc_applied()
            print("FS_STARTED", flush=True)
            return 0
    if not start_service(a.enhancer):
        print("FS_FAILED start", flush=True)
        return 1
    if dlc_ok:
        _mark_dlc_applied()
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
