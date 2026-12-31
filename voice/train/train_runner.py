# -*- coding: utf-8 -*-
"""Train one RVC v2 48 kHz voice with the standard trainer on a Colab T4 runtime.

Started detached by `rvc_train.sh start`:
    nohup python3 -u /content/train/train_runner.py \
        --job-id JOB --voice-id VOICE --name smoke --voice-name "Мой голос" \
        --epochs 250 --batch 8 \
        --manifest-url http://127.0.0.1:19000/voice/train_jobs/JOB/dataset_manifest.json \
        --dataset-base-url http://127.0.0.1:19000/voice/train_jobs/JOB/dataset \
        --upload-url http://127.0.0.1:19002/upload \
        --engine /content/train/engine --jobs /content/train/jobs

Job dir layout (on the runtime):
    /content/train/jobs/<job_id>/{dataset,runs,out,progress.json,train.log,voice.zip,train.pid,cancel}
    /content/train/jobs/<job_id>/runs/<name>/  run dir: sliced_audios, extracted, f0,
        G_*.pth, D_*.pth, <name>_<epoch>e_<step>s.pth, <name>.index, config.json,
        model_info.json, training_data.json, eval/ (tensorboard), standard_owner.json

Cross-machine checkpoint resume (T4 VMs are killed after ~10-30 min idle or when the
Colab time runs out; a new T4 gets a fresh VM):
  * The PC keeps the latest checkpoint set in voice/train_jobs/<job_id>/ckpt/:
    per epoch save the standard trainer writes G_*/D_* (all weights + optimizer
    state, ~400-600 MB each), <name>_<epoch>e_<step>s.pth (generator weights for
    export, ~60 MB), config.json, model_info.json, training_data.json and an
    `epoch.txt` progress note.  On resume Applio's train.py loads
    latest_checkpoint_path(run_dir, "D_*.pth") / ("G_*.pth") and continues from the
    next epoch; standard_train.py sees G_*/D_* and continues the run.  The export
    step needs the .index and f0_voiced, which the continuing trainer rebuilds
    from the dataset (sliced_audios/f0/extracted are cleared on continue, then
    re-created), and `_<epoch>e_<step>s.pth`, which Applio writes for every epoch
    >= 20% of the run and always on the last epoch (the best-checkpoint selector
    uses those file names plus the eval/ tensorboard events).
  * Before launching standard_train.py the runner PULLS that checkpoint set from
    the PC into runs/<name>/ and only then launches the trainer (no --fresh when a
    checkpoint is present).  Checkpoints are written by a helper thread WHILE the
    trainer runs: a save is copied to a staging dir only when G_*/D_*/.pth files
    are complete (size-stable for 2 s), so a file the trainer is still writing is
    never uploaded.
  * Uploads go to the PC's 19002 receiver (POST /train_ckpt?job_id=..&name=..),
    streamed with urllib; a small `epoch.txt` note ("epoch=N/<total> job=<id>")
    is uploaded only after the big files of that generation are stored, so the PC
    can restore the last COMPLETE checkpoint.  Throttled: a new epoch upload at
    most once per --ckpt-interval seconds (default 90; 0 disables uploads).

Steps:
  a) pull checkpoint set from PC (if any) into runs/<name>/
  b) pull dataset files listed in dataset_manifest.json (skip matching sizes)
  c) run tools/standard_train.py with the engine venv python (cwd=applio);
     upload checkpoints after each save
  d) on OOM retry with batch//2 and --no-gpu-cache, up to 2 retries
  e) post-process out/: meta.json (source=rvc-cloud-trainer, name=<voice-name>),
     rvc.json (standard-compatible), verify voice.onnx/index.npy/reference.wav,
     zip 5 files -> voice.zip, POST to upload-url?name=<voice_id>.zip (retry 3)
  f) errors -> state=failed + short error + train.log tail
  g) SIGTERM or <job>/cancel file -> state=cancelled, child killed

progress.json (atomic tmp+rename, refreshed at least every 5 s):
    {"job_id","voice_id","state","step","steps","label","epoch","epochs","batch",
     "started","updated","error","log_tail","pid","ckpt_uploaded","ckpt_epoch"}
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import train_common as C  # noqa: E402

STEPS = 5
OOM_TOKENS = ("out of memory", "out of graphics memory", "bad allocation", "memory allocation failure",
              "cublas_status_alloc_failed", "cudnn_status_alloc_failed")
VOICE_FILES = ("voice.onnx", "index.npy", "rvc.json", "meta.json", "reference.wav")
MAX_OOM_RETRIES = 2
CANCEL = threading.Event()
CHILD = {"proc": None}
STATE_LOCK = threading.Lock()
STATE = {
    "job_id": "", "voice_id": "", "state": "pulling", "step": 1, "steps": STEPS,
    "label": "Подготовка", "epoch": 0, "epochs": 0, "batch": 0, "started": 0.0,
    "updated": 0.0, "error": "", "log_tail": [], "pid": os.getpid(),
    "ckpt_uploaded": 0, "ckpt_epoch": 0,
}
JOB_DIR = Path(".")

# --------------------------------------------------------------------------- #
# checkpoint sync constants (match the standard trainer / Applio names)
# --------------------------------------------------------------------------- #
CKPT_EPOCH_RE = re.compile(r"^(G|D)_.*\.pth$")
CKPT_WEIGHT_RE = re.compile(r"^(?P<name>.+)_(?P<epoch>\d+)e_(?P<step>\d+)s\.pth$")
# Small files of the run needed to select/export the best checkpoint on resume.
CKPT_SMALL_FILES = ("config.json", "model_info.json", "training_data.json", "standard_owner.json", "epoch.txt")
CKPT_NOTE = "epoch.txt"
CKPT_NOTE_RE = re.compile(r"^epoch=(\d+)/(\d+)\s+job=(\S+)")
CKPT_PULL_ORDER = ("config.json", "model_info.json", "training_data.json", "standard_owner.json")
CKPT_PULL_MAX = 64          # at most this many files pulled on resume (newest first)
CKPT_UPLOAD_MAX = 8         # cap per generation: note + small files + latest pth pair + weight
CKPT_STAGING_SECS = 2.0     # a file must keep the same size this long to count as finished
CKPT_HTTP_TIMEOUT = 600.0   # seconds per upload request (big .pth over the tunnel)
CKPT_BACKOFF_BASE = 5.0     # retry delay after a failed upload (doubles, capped at 60 s)


def log(msg: str) -> None:
    line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
    print(line, flush=True)
    try:
        with open(JOB_DIR / "runner.log", "a", encoding="utf-8", errors="replace") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def write_progress(force_tail: bool = False) -> None:
    """Atomically write progress.json including the current train.log tail."""
    with STATE_LOCK:
        st = dict(STATE)
    st["updated"] = C.now()
    st["pid"] = os.getpid()
    st["log_tail"] = C.tail_text(JOB_DIR / "train.log", 15) if (force_tail or (JOB_DIR / "train.log").exists()) else []
    try:
        C.write_json_atomic(JOB_DIR / "progress.json", st)
    except Exception as exc:  # noqa: BLE001
        print("[runner] progress write failed: %r" % (exc,), flush=True)


def set_state(**kw) -> None:
    with STATE_LOCK:
        STATE.update(kw)
        STATE["updated"] = C.now()
    write_progress()


def is_cancelled() -> bool:
    if CANCEL.is_set():
        return True
    if (JOB_DIR / "cancel").exists():
        CANCEL.set()
        return True
    return False


def _on_signal(signum, frame):  # noqa: ARG001
    CANCEL.set()
    kill_child()
    log("signal %d received; cancelling" % signum)


def kill_child() -> None:
    proc = CHILD.get("proc")
    if proc is None:
        return
    try:
        if proc.poll() is None:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except Exception:  # noqa: BLE001
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass
    try:
        proc.wait(timeout=10)
    except Exception:  # noqa: BLE001
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass


# --------------------------------------------------------------------------- #
# shared HTTP helpers (PC static server 19000 + upload receiver 19002 over the
# reverse SSH tunnel; pure urllib, no curl dependency for checkpoints)
# --------------------------------------------------------------------------- #
def http_get_bytes(url: str, timeout: float = 60.0, tries: int = 4) -> bytes:
    last = None
    for attempt in range(1, max(1, tries) + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "RVC-Colab-Trainer/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt < tries:
                time.sleep(2 * attempt)
    raise IOError("GET %s failed: %r" % (url, last))


def http_post_file(url: str, path: Path, timeout: float = CKPT_HTTP_TIMEOUT, tries: int = 3) -> dict:
    """POST raw file bytes to the PC receiver. Returns the parsed JSON reply.

    Content-Length is set explicitly so the receiver can stream the body to disk.
    Raises IOError after `tries` failed attempts.
    """
    size = path.stat().st_size
    last = None
    for attempt in range(1, max(1, tries) + 1):
        if is_cancelled():
            raise KeyboardInterrupt()
        try:
            req = urllib.request.Request(
                url, data=None, method="POST",
                headers={"Content-Type": "application/octet-stream", "Content-Length": str(size),
                         "User-Agent": "RVC-Colab-Trainer/1.0"})
            with open(path, "rb") as f:
                req.data = f  # http.client streams a file object with a known length
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    body = r.read().decode("utf-8", "replace")
            try:
                obj = json.loads(body)
            except Exception:  # noqa: BLE001
                obj = None
            if isinstance(obj, dict) and obj.get("ok"):
                return obj
            last = RuntimeError("receiver rejected %s: %s" % (path.name, body[:200]))
        except KeyboardInterrupt:
            raise
        except Exception as exc:  # noqa: BLE001
            last = exc
        if attempt < tries:
            time.sleep(CKPT_BACKOFF_BASE * attempt)
    raise IOError("POST %s failed: %r" % (url, last))


def _download_to(url: str, dst: Path, timeout: float = 600.0, tries: int = 4) -> int:
    """Download url to dst atomically; returns size."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    part = dst.with_name(dst.name + ".part")
    last = None
    for attempt in range(1, max(1, tries) + 1):
        if is_cancelled():
            raise KeyboardInterrupt()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "RVC-Colab-Trainer/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r, open(part, "wb") as f:
                n = 0
                while True:
                    if is_cancelled():
                        raise KeyboardInterrupt()
                    block = r.read(1 << 20)
                    if not block:
                        break
                    f.write(block)
                    n += len(block)
            if n <= 0:
                raise IOError("empty response")
            os.replace(part, dst)
            return n
        except KeyboardInterrupt:
            try:
                part.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        except Exception as exc:  # noqa: BLE001
            last = exc
            try:
                part.unlink(missing_ok=True)
            except OSError:
                pass
            if attempt < tries:
                time.sleep(2 * attempt)
    raise IOError("download %s failed: %r" % (url, last))


# --------------------------------------------------------------------------- #
# checkpoint set selection (shared by pull + upload; pure-ish, unit testable)
# --------------------------------------------------------------------------- #
def _chan_key(path: Path) -> tuple:
    """Sort key: numeric epoch/step suffix when present, else mtime/name."""
    m = CKPT_WEIGHT_RE.match(path.name)
    if m:
        return (1, int(m.group("epoch")), int(m.group("step")), path.name)
    return (0, 0, 0, path.name)


def newest_pth(directory: Path, prefix: str) -> Path | None:
    """Newest complete-looking G_* / D_* checkpoint (by mtime, then name)."""
    try:
        files = [p for p in directory.glob(prefix + "_*.pth") if p.is_file() and p.stat().st_size > 0]
    except OSError:
        return None
    if not files:
        return None
    files.sort(key=lambda p: (p.stat().st_mtime, p.name))
    return files[-1]


def select_ckpt_files(run_dir: Path, prev: dict | None = None,
                      staging_secs: float = CKPT_STAGING_SECS) -> tuple[dict, dict]:
    """Choose the latest checkpoint generation to sync.

    Returns (files, meta):
      files: {"G": Path, "D": Path, "weight": Path, "small": [Path, ...]} present entries only
      meta : {"epoch": int, "step": int, "names": {key: [name, size]}, "signature": str}
    A generation is only accepted when its G_ and D_ files have had the same size
    for `staging_secs` (not being written right now) and the numeric generation
    is newer than `prev`'s generation (when prev is given).
    """
    run_dir = Path(run_dir)
    out = {"small": []}
    meta = {"epoch": 0, "step": 0, "names": {}, "signature": ""}
    for fn in CKPT_SMALL_FILES:
        p = run_dir / fn
        if p.is_file() and p.stat().st_size > 0:
            if fn == CKPT_NOTE:
                continue
            out["small"].append(p)
    g = newest_pth(run_dir, "G")
    d = newest_pth(run_dir, "D")
    if g is None or d is None:
        return out, meta
    # generation numbers often match (Applio saves both in the same epoch); allow a
    # mismatch only when the older one is from the previous epoch (crash between saves).
    if not _size_stable(g, staging_secs) or not _size_stable(d, staging_secs):
        return out, meta
    out["G"] = g
    out["D"] = d
    weight = None
    for p in sorted(run_dir.glob("*.pth"), key=_chan_key):
        if CKPT_WEIGHT_RE.match(p.name) and p.is_file() and p.stat().st_size > 0 and p not in (g, d):
            weight = p
    if weight is not None and not _size_stable(weight, staging_secs):
        weight = None
    if weight is not None:
        out["weight"] = weight
    # generation identity from the G_/D_ numeric suffix; fall back to mtime
    ge = _suffix_numbers(g)
    de = _suffix_numbers(d)
    gen = (max(ge[0], de[0]), max(ge[1], de[1]))
    if gen == (0, 0):
        gen = (0, int(max(g.stat().st_mtime, d.stat().st_mtime)))
    if prev is not None and prev.get("gen") is not None and prev["gen"] >= gen:
        return {"small": out["small"]}, {"epoch": 0, "step": 0, "names": {}, "signature": ""}
    names = {}
    for key in ("G", "D", "weight"):
        p = out.get(key)
        if p is not None:
            names[key] = [p.name, p.stat().st_size]
    for p in out["small"]:
        names["small:" + p.name] = [p.name, p.stat().st_size]
    meta.update(epoch=gen[0], step=gen[1], gen=gen, names=names,
                signature="|".join("%s:%s:%s" % (k, v[0], v[1]) for k, v in sorted(names.items())))
    return out, meta


def _suffix_numbers(p: Path) -> tuple[int, int]:
    m = CKPT_WEIGHT_RE.match(p.name)
    if m:
        return int(m.group("epoch")), int(m.group("step"))
    nums = re.findall(r"\d+", p.name)
    if nums:
        try:
            return int(nums[-1]), 0
        except ValueError:
            pass
    return 0, 0


def _size_stable(p: Path, secs: float) -> bool:
    if secs <= 0:
        return True
    try:
        st1 = p.stat()
        time.sleep(secs)
        st2 = p.stat()
        return st1.st_size == st2.st_size and st1.st_mtime == st2.st_mtime
    except OSError:
        return False


# --------------------------------------------------------------------------- #
# checkpoint pull (at start, before the trainer) + upload (during training)
# --------------------------------------------------------------------------- #
def _receiver_base(pc_url: str) -> str:
    """19002 receiver root derived from the 19000 static root (or an explicit URL)."""
    return re.sub(r":19000(?=/|$)", ":19002", pc_url.rstrip("/"))


def pull_ckpt(pc_url: str, job_id: str, run_dir: Path, name: str, receiver_url: str = "") -> dict:
    """Download the latest complete checkpoint set from the PC into run_dir.

    Uses the receiver's JSON listing (GET /train_ckpt?job_id=..) when reachable,
    otherwise falls back to the static server (epoch.txt + common names).  Only
    files that are absent or differ in size are downloaded.  Returns
    {"pulled": n, "epoch": e}.
    """
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    pc_url = pc_url.rstrip("/")
    receiver = (receiver_url or _receiver_base(pc_url)).rstrip("/")
    job_rel = "voice/train_jobs/%s/ckpt" % job_id
    listing: list[dict] = []
    note_epoch = -1
    try:
        obj = json.loads(http_get_bytes("%s/train_ckpt?job_id=%s" % (receiver, urllib.parse.quote(job_id)),
                                        timeout=30.0, tries=2).decode("utf-8", "replace"))
        if isinstance(obj, dict) and obj.get("ok"):
            listing = [e for e in (obj.get("files") or []) if isinstance(e, dict)]
    except Exception as exc:  # noqa: BLE001
        log("ckpt: receiver list unavailable (%r)" % (exc,))
    if not listing:
        # fallback: static server listing of the known small files only
        for fn in (CKPT_NOTE,) + CKPT_PULL_ORDER:
            try:
                raw = http_get_bytes("%s/%s/%s" % (pc_url, job_rel, urllib.parse.quote(fn)), timeout=30.0, tries=1)
                if fn == CKPT_NOTE:
                    m = CKPT_NOTE_RE.match(raw.decode("utf-8", "replace").strip())
                    if m:
                        note_epoch = int(m.group(1))
                else:
                    listing.append({"name": fn, "size": len(raw), "_static": True})
            except Exception:  # noqa: BLE001
                continue
    else:
        note = next((e for e in listing if e.get("name") == CKPT_NOTE), None)
        if note:
            try:
                raw = http_get_bytes("%s/train_ckpt?job_id=%s&name=%s" %
                                     (receiver, urllib.parse.quote(job_id), CKPT_NOTE), timeout=20.0, tries=1)
                m = CKPT_NOTE_RE.match(raw.decode("utf-8", "replace").strip())
                if m:
                    note_epoch = int(m.group(1))
            except Exception:  # noqa: BLE001
                note_epoch = -1

    by_name = {str(e.get("name") or ""): e for e in listing if e.get("name")}
    chosen: dict[str, dict] = {}
    for fn in CKPT_PULL_ORDER:
        if fn in by_name:
            chosen[fn] = by_name[fn]
    g_names = [n for n in by_name if n.startswith("G_") and n.endswith(".pth")]
    if g_names:
        def g_key(n):
            return (_suffix_numbers(Path(n))[0], by_name[n].get("mtime", 0))
        pick_g = None
        for n in sorted(g_names, key=g_key, reverse=True):
            if note_epoch < 0 or _suffix_numbers(Path(n))[0] <= note_epoch:
                pick_g = n
                break
        if pick_g is None:
            pick_g = sorted(g_names, key=g_key, reverse=True)[0]
        chosen[pick_g] = by_name[pick_g]
        g_ep = _suffix_numbers(Path(pick_g))[0]
        d_names = [n for n in by_name if n.startswith("D_") and n.endswith(".pth")]
        exact = [n for n in d_names if n[2:] == pick_g[2:]]
        if exact:
            pick_d = exact[0]
        elif d_names:
            pick_d = max(d_names, key=lambda n: _suffix_numbers(Path(n))[0])
        else:
            pick_d = None
        if pick_d:
            chosen[pick_d] = by_name[pick_d]
        w_names = [n for n in by_name if CKPT_WEIGHT_RE.match(n) and not n.startswith(("G_", "D_"))]
        if w_names:
            pick_w = None
            for n in sorted(w_names, key=lambda n: _suffix_numbers(Path(n)), reverse=True):
                if g_ep <= 0 or _suffix_numbers(Path(n))[0] <= g_ep:
                    pick_w = n
                    break
            if pick_w is None:
                pick_w = max(w_names, key=lambda n: _suffix_numbers(Path(n)))
            chosen[pick_w] = by_name[pick_w]

    pulled = 0
    epoch = 0
    for fn in sorted(chosen):
        entry = chosen[fn]
        if "/" in fn or "\\" in fn or fn.startswith("."):
            continue
        dst = run_dir / fn
        want = int(entry.get("size") or 0)
        if want > 0 and dst.is_file() and dst.stat().st_size == want:
            if fn.startswith("G_"):
                epoch = max(epoch, _suffix_numbers(dst)[0])
            continue
        url = "%s/%s/%s" % (pc_url, job_rel, urllib.parse.quote(fn))
        try:
            n = _download_to(url, dst, timeout=600.0, tries=3)
            pulled += 1
            if fn.startswith("G_"):
                epoch = max(epoch, _suffix_numbers(dst)[0])
            log("ckpt: pulled %s (%d bytes)" % (fn, n))
        except Exception as exc:  # noqa: BLE001
            log("ckpt: pull %s failed: %r" % (fn, exc))
    if pulled:
        log("ckpt: restored %d file(s), latest epoch %d" % (pulled, epoch))
    return {"pulled": pulled, "epoch": epoch}


class CkptUploader(threading.Thread):
    """Background thread: after each epoch save upload the newest checkpoint set.

    Only complete generations are uploaded (G_/D_ must be size-stable for 2 s);
    the epoch.txt note is uploaded AFTER the big files, so a resume only accepts
    a fully stored generation.  Throttled by `interval` seconds (0 = no uploads).
    """

    def __init__(self, run_dir: Path, job_id: str, name: str, upload_base: str,
                 interval: float = 90.0, first_delay: float = 15.0):
        super().__init__(daemon=True)
        self.run_dir = Path(run_dir)
        self.job_id = job_id
        self.name = name
        self.upload_base = upload_base.rstrip("/")
        self.interval = max(0.0, float(interval))
        self.first_delay = max(0.0, float(first_delay))
        self.stop_evt = threading.Event()
        self.wake_evt = threading.Event()
        self.prev: dict | None = None      # last fully uploaded generation
        self._sent: dict = {}              # signature -> set(names already stored on the PC)
        self._last_upload = 0.0
        self.uploaded = 0
        self.epoch = 0
        self.last_error = ""

    def stop(self) -> None:
        self.stop_evt.set()
        self.wake_evt.set()

    def poke(self) -> None:
        """Called after an epoch is announced: maybe upload sooner."""
        self.wake_evt.set()

    def run(self) -> None:
        if self.interval <= 0:
            return
        if self.stop_evt.wait(self.first_delay):
            return
        while not self.stop_evt.is_set():
            try:
                self.upload_once()
            except KeyboardInterrupt:
                return
            except Exception as exc:  # noqa: BLE001
                self.last_error = "%r" % (exc,)
                log("ckpt: upload loop error: %r" % (exc,))
            due = self._last_upload + self.interval if self._last_upload else 0.0
            while not self.stop_evt.is_set():
                now = time.time()
                wait = max(0.0, due - now)
                if wait <= 0:
                    break
                if self.wake_evt.wait(min(wait, 5.0)):
                    self.wake_evt.clear()
                    # a fresh save arrived: upload now instead of waiting out the throttle,
                    # unless nothing new is ready (the next upload_once is cheap then)
                    break
                if self.stop_evt.is_set():
                    return
            self.wake_evt.clear()

    def upload_once(self) -> bool:
        files, meta = select_ckpt_files(self.run_dir, prev=self.prev)
        if not files.get("G") or not files.get("D"):
            return False
        sig = meta.get("signature") or ""
        if sig and self.prev and sig == self.prev.get("signature"):
            return False
        t0 = time.time()
        order = [("G", files["G"]), ("D", files["D"])]
        if files.get("weight") is not None:
            order.append(("weight", files["weight"]))
        sent_names = self._sent.setdefault(sig, set())
        sent: list[tuple[str, int]] = []
        for _kind, p in order:
            if p.name in sent_names:
                continue
            url = "%s/train_ckpt?job_id=%s&name=%s" % (
                self.upload_base, urllib.parse.quote(self.job_id), urllib.parse.quote(p.name))
            obj = http_post_file(url, p)
            sent_names.add(p.name)
            sent.append((p.name, int(obj.get("size") or p.stat().st_size)))
        for p in files.get("small", []):
            if p.name in sent_names:
                continue
            url = "%s/train_ckpt?job_id=%s&name=%s" % (
                self.upload_base, urllib.parse.quote(self.job_id), urllib.parse.quote(p.name))
            try:
                http_post_file(url, p, timeout=120.0, tries=2)
                sent_names.add(p.name)
            except Exception as exc:  # noqa: BLE001
                log("ckpt: small file %s not uploaded: %r" % (p.name, exc))
        # the epoch note goes LAST: a resume accepts a generation only after its
        # G/D/weight files are all stored on the PC
        note = "epoch=%d/%d job=%s updated=%.0f\n" % (
            int(meta.get("epoch") or 0), int(STATE.get("epochs") or 0), self.job_id, time.time())
        tmp = self.run_dir / CKPT_NOTE
        try:
            tmp.write_text(note, encoding="utf-8")
        except OSError:
            pass
        try:
            url = "%s/train_ckpt?job_id=%s&name=%s" % (
                self.upload_base, urllib.parse.quote(self.job_id), urllib.parse.quote(CKPT_NOTE))
            http_post_file(url, tmp, timeout=60.0, tries=2)
        except Exception as exc:  # noqa: BLE001
            log("ckpt: note not uploaded: %r" % (exc,))
            return False
        self.prev = meta
        self.uploaded += 1
        self.epoch = int(meta.get("epoch") or 0)
        self._last_upload = time.time()
        set_state(ckpt_uploaded=self.uploaded, ckpt_epoch=self.epoch)
        mb = sum(sz for _n, sz in sent) / 1e6
        log("ckpt: uploaded epoch %d (%s, %.0f MB in %.0fs)" %
            (self.epoch, ", ".join(n for n, _s in sent) or "note only", mb, time.time() - t0))
        return True


# --------------------------------------------------------------------------- #
# dataset pull
# --------------------------------------------------------------------------- #
def pull_dataset(manifest_url: str, base_url: str, dataset_dir: Path) -> int:
    """Download every file in the manifest; returns bytes downloaded."""
    dataset_dir.mkdir(parents=True, exist_ok=True)
    set_state(state="pulling", step=1, label="Скачиваю записи", error="")
    manifest = None
    last = None
    for attempt in range(6):
        try:
            req = urllib.request.Request(manifest_url, headers={"User-Agent": "RVC-Colab-Trainer/1.0"})
            with urllib.request.urlopen(req, timeout=60) as r:
                manifest = json.loads(r.read().decode("utf-8"))
            break
        except Exception as exc:  # noqa: BLE001
            last = exc
            log("manifest attempt %d failed: %r" % (attempt + 1, exc))
            if is_cancelled():
                raise KeyboardInterrupt()
            time.sleep(2 + attempt)
    if manifest is None:
        raise RuntimeError("cannot fetch dataset manifest: %r" % (last,))
    if isinstance(manifest, dict):
        manifest = manifest.get("files") or manifest.get("dataset") or []
    if not isinstance(manifest, list) or not manifest:
        raise RuntimeError("dataset manifest is empty or invalid")

    total = sum(int(e.get("size") or 0) for e in manifest if isinstance(e, dict))
    done = 0
    got_bytes = 0
    for entry in manifest:
        if is_cancelled():
            raise KeyboardInterrupt()
        name = str(entry.get("name") or "")
        size = int(entry.get("size") or 0)
        # only plain file names inside the dataset dir
        if not name or "/" in name or "\\" in name or name in (".", ".."):
            raise RuntimeError("bad dataset entry name: %r" % (name,))
        dst = dataset_dir / name
        done += 1
        if dst.is_file() and (size <= 0 or dst.stat().st_size == size):
            got_bytes += dst.stat().st_size
            log("dataset: %s already present (%d bytes)" % (name, dst.stat().st_size))
            continue
        url = base_url.rstrip("/") + "/" + urllib.parse.quote(name)
        part = dst.with_name(dst.name + ".part")
        ok = False
        err = None
        for attempt in range(5):
            if is_cancelled():
                raise KeyboardInterrupt()
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "RVC-Colab-Trainer/1.0"})
                with urllib.request.urlopen(req, timeout=120) as r, open(part, "wb") as f:
                    n = 0
                    while True:
                        if is_cancelled():
                            raise KeyboardInterrupt()
                        block = r.read(1 << 20)
                        if not block:
                            break
                        f.write(block)
                        n += len(block)
                        set_state(label="Скачиваю записи (%d/%d: %s, %.0f%%)" %
                                  (done, len(manifest), name, 100.0 * (got_bytes + n) / max(total, 1)))
                if size > 0 and n != size:
                    raise IOError("size mismatch: got %d, want %d" % (n, size))
                os.replace(part, dst)
                got_bytes += n
                ok = True
                log("dataset: fetched %s (%d bytes)" % (name, n))
                break
            except KeyboardInterrupt:
                raise
            except Exception as exc:  # noqa: BLE001
                err = exc
                try:
                    if part.exists():
                        part.unlink()
                except OSError:
                    pass
                log("dataset: %s attempt %d failed: %r" % (name, attempt + 1, exc))
                time.sleep(2 + attempt)
        if not ok:
            raise RuntimeError("cannot download %s: %r" % (name, err))
    log("dataset ready: %d files, %.1f MB in %s" % (len(manifest), got_bytes / 1e6, dataset_dir))
    return got_bytes


# --------------------------------------------------------------------------- #
# training run
# --------------------------------------------------------------------------- #
def run_trainer(args, run_dir: Path, out_dir: Path, batch: int, gpu_cache: bool, attempt: int,
                uploader: CkptUploader | None = None) -> tuple[int, bool, str, int]:
    """Run standard_train.py once. Returns (rc, oom, log_text, last_epoch)."""
    tools = Path(args.engine) / "tools"
    vpy = Path(args.engine) / "venv" / "bin" / "python"
    applio = Path(args.engine) / "applio"
    train_log = JOB_DIR / "train.log"
    log("starting standard_train (attempt %d, batch=%d, epochs=%d, gpu_cache=%s)" %
        (attempt, batch, args.epochs, gpu_cache))
    cmd = [str(vpy), "-u", str(tools / "standard_train.py"),
           "--name", args.name, "--dataset", str(JOB_DIR / "dataset"), "--runs", str(JOB_DIR / "runs"),
           "--out", str(out_dir), "--epochs", str(args.epochs), "--batch", str(batch),
           "--basis", "titan", "--tools", str(tools), "--owner", args.voice_id]
    if not gpu_cache:
        cmd.append("--no-gpu-cache")
    env = dict(os.environ, PYTHONUNBUFFERED="1", MPLBACKEND="Agg",
               APPLIO_LOGS_ROOT=str(JOB_DIR / "runs"))
    # Continue from the last saved checkpoint when one exists (local or pulled
    # from the PC); only a truly fresh run gets --fresh.
    has_ckpt = any(run_dir.glob("G_*.pth")) or any(run_dir.glob("D_*.pth")) or any(run_dir.glob("*_*e_*s.pth"))
    if not has_ckpt and attempt == 0:
        cmd.append("--fresh")
    if has_ckpt:
        log("resuming from checkpoints in %s" % run_dir)
    if is_cancelled():
        return 130, False, "", 0
    with open(train_log, "a", encoding="utf-8", errors="replace") as lf:
        lf.write("\n=== attempt %d: %s ===\n" % (attempt, " ".join(cmd)))
        lf.flush()
        proc = subprocess.Popen(cmd, cwd=str(applio), stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                errors="replace", bufsize=1, env=env, start_new_session=True)
        CHILD["proc"] = proc
        oom = False
        disk_full = False
        last_epoch = 0
        last_flush = time.time()
        stop_watch = threading.Event()

        def watcher():
            nonlocal last_flush
            while proc.poll() is None and not stop_watch.is_set():
                if is_cancelled():
                    log("cancel requested; killing trainer")
                    kill_child()
                    return
                time.sleep(0.5)

        wt = threading.Thread(target=watcher, daemon=True)
        wt.start()
        try:
            for line in proc.stdout:
                line = line.rstrip("\r\n")
                if not line:
                    continue
                lf.write(line + "\n")
                lf.flush()
                low = line.lower()
                if any(tok in low for tok in OOM_TOKENS):
                    oom = True
                if "no space left on device" in low or "errno 28" in low or "not enough space on the disk" in low:
                    disk_full = True
                if line.startswith("@@"):
                    try:
                        ev = json.loads(line[2:])
                    except Exception:  # noqa: BLE001
                        ev = None
                    if isinstance(ev, dict):
                        if "step" in ev:
                            last_step = int(ev.get("step") or 1)
                            last_label = str(ev.get("label") or "")
                            set_state(step=max(1, min(STEPS, last_step)), label=last_label,
                                      state="running" if last_step <= 3 else ("exporting" if last_step >= 5 else "running"))
                        if "epoch" in ev:
                            last_epoch = int(ev.get("epoch") or 0)
                            set_state(epoch=last_epoch)
                            log("epoch %d/%d" % (last_epoch, args.epochs))
                            if uploader is not None:
                                uploader.poke()
                        if "done" in ev:
                            set_state(state="exporting", step=5, label="Экспорт голоса")
                elif any(k in low for k in ("error", "traceback")):
                    log(line[:300])
                # keep progress fresh (<= 5 s) even during long silent phases
                if time.time() - last_flush > 5:
                    last_flush = time.time()
                    set_state(state=STATE["state"], step=STATE["step"], label=STATE["label"])
            rc = proc.wait()
        finally:
            stop_watch.set()
            if proc.poll() is None:
                kill_child()
            CHILD["proc"] = None
            wt.join(timeout=2)
    return rc, oom or disk_full, "", last_epoch


def post_process_export(out_dir: Path, voice_id: str, voice_name: str) -> None:
    """Write meta.json/rvc.json (standard RVC format) and verify the export."""
    log("post-processing export in %s" % out_dir)
    meta_path = out_dir / "meta.json"
    if not meta_path.is_file():
        raise RuntimeError("export did not produce meta.json")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["source"] = "rvc-cloud-trainer"
    if voice_name:
        meta["name"] = voice_name
    meta.setdefault("id", voice_id)
    epochs = meta.get("epochs") or meta.get("onnx_epoch") or 0
    rvc = {
        "base": meta.get("base", "titan_medium"),
        "epochs": epochs,
        "trained_epochs": meta.get("trained_epochs", epochs),
        "onnx_epoch": meta.get("onnx_epoch", epochs),
        "f0_median": meta.get("f0_median", 0),
        "register": meta.get("register", ""),
        "has_index": meta.get("has_index", True),
        "index_source": meta.get("index_source", "recording_features"),
        "source": "rvc-cloud-trainer",
        "speakers": meta.get("speakers", 1),
        "sr": 48000,
        "version": "v2",
        "vocoder": "HiFi-GAN",
    }
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "rvc.json").write_text(json.dumps(rvc, ensure_ascii=False, indent=2), encoding="utf-8")
    # reference.wav: standard_train does not create it; use first 30 s of the
    # dataset's first wav (the standard export rule).
    ref = out_dir / "reference.wav"
    if not ref.is_file() or ref.stat().st_size == 0:
        try:
            import wave

            srcdir = JOB_DIR / "dataset"
            src = next(iter(sorted(srcdir.glob("*.wav"))), None)
            if src is not None:
                with wave.open(str(src), "rb") as w:
                    sr, ch, sw = w.getframerate(), w.getnchannels(), w.getsampwidth()
                    n = min(w.getnframes(), sr * 30)
                    frames = w.readframes(n)
                with wave.open(str(ref), "wb") as w:
                    w.setnchannels(ch)
                    w.setsampwidth(sw)
                    w.setframerate(sr)
                    w.writeframes(frames)
                log("reference.wav written (%d frames, %d Hz)" % (n, sr))
        except Exception as exc:  # noqa: BLE001
            log("WARN: could not create reference.wav: %r" % (exc,))
    missing = [f for f in VOICE_FILES if not (out_dir / f).is_file() or (out_dir / f).stat().st_size == 0]
    if missing:
        raise RuntimeError("export incomplete, missing: %s" % ", ".join(missing))
    for f in ("voice.onnx", "index.npy", "rvc.json", "meta.json", "reference.wav"):
        log("  %-14s %10d bytes" % (f, (out_dir / f).stat().st_size))


def zip_voice(out_dir: Path, zip_path: Path) -> int:
    tmp = zip_path.with_name(zip_path.name + ".tmp")
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_STORED) as z:
        for fn in VOICE_FILES:
            z.write(out_dir / fn, arcname=fn)
    os.replace(tmp, zip_path)
    return zip_path.stat().st_size


def upload_voice(zip_path: Path, upload_url: str, voice_id: str) -> tuple[bool, str]:
    """POST voice.zip to the PC upload receiver (curl with retries)."""
    name = "%s.zip" % voice_id
    url = upload_url + ("&" if "?" in upload_url else "?") + "name=" + urllib.parse.quote(name)
    last = ""
    for attempt in range(1, 4):
        if is_cancelled():
            return False, "cancelled"
        set_state(state="uploading", label="Отправляю голос на ПК (%d/3)" % attempt)
        try:
            r = subprocess.run(["curl", "-sS", "-m", "300", "-X", "POST",
                                "--data-binary", "@" + str(zip_path), url],
                               capture_output=True, text=True, timeout=320)
            out = (r.stdout or "").strip()
            log("upload attempt %d rc=%d resp=%s" % (attempt, r.returncode, out[:300]))
            try:
                obj = json.loads(out)
            except Exception:  # noqa: BLE001
                obj = None
            if r.returncode == 0 and isinstance(obj, dict) and obj.get("ok"):
                return True, out
            last = (out or r.stderr or "").strip()[:300] or ("rc=%d" % r.returncode)
        except Exception as exc:  # noqa: BLE001
            last = repr(exc)
            log("upload attempt %d failed: %r" % (attempt, exc))
        time.sleep(3 * attempt)
    return False, last


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="RVC cloud trainer runner")
    ap.add_argument("--job-id", required=True)
    ap.add_argument("--voice-id", required=True)
    ap.add_argument("--name", required=True, help="training run name (standard_train --name)")
    ap.add_argument("--voice-name", default="", help="display name for meta.json")
    ap.add_argument("--epochs", type=int, default=250)
    ap.add_argument("--batch", type=int, default=8)
    ap.add_argument("--manifest-url", required=True)
    ap.add_argument("--dataset-base-url", required=True)
    ap.add_argument("--upload-url", required=True)
    ap.add_argument("--engine", default=C.DEFAULT_ENGINE)
    ap.add_argument("--jobs", default=C.DEFAULT_JOBS)
    ap.add_argument("--pc-url", default="", help="PC static server root (default: derived from --upload-url, :19000)")
    ap.add_argument("--ckpt-url", default="", help="PC checkpoint receiver root (default: derived from --upload-url)")
    ap.add_argument("--ckpt-interval", type=float, default=90.0,
                    help="min seconds between checkpoint uploads (0 disables; default 90)")
    ap.add_argument("--no-ckpt-pull", action="store_true", help="do not pull a checkpoint from the PC on start")
    args = ap.parse_args(argv)

    global JOB_DIR
    JOB_DIR = Path(args.jobs) / args.job_id
    dataset_dir = JOB_DIR / "dataset"
    runs_dir = JOB_DIR / "runs"
    run_dir = runs_dir / args.name
    out_dir = JOB_DIR / "out"
    zip_path = JOB_DIR / "voice.zip"
    JOB_DIR.mkdir(parents=True, exist_ok=True)
    runs_dir.mkdir(parents=True, exist_ok=True)
    run_dir.mkdir(parents=True, exist_ok=True)

    # derive PC URLs from --upload-url (http://127.0.0.1:19002/upload) unless given
    up = urllib.parse.urlparse(args.upload_url)
    ckpt_base = args.ckpt_url.rstrip("/") if args.ckpt_url else "%s://%s" % (up.scheme or "http", up.netloc)
    pc_url = args.pc_url.rstrip("/") if args.pc_url else "%s://%s" % (up.scheme or "http",
                                                                      up.netloc.replace(":19002", ":19000"))

    (JOB_DIR / "cancel").unlink(missing_ok=True)
    (JOB_DIR / "train.pid").write_text(str(os.getpid()), encoding="utf-8")
    started = C.now()
    STATE.update({"job_id": args.job_id, "voice_id": args.voice_id, "state": "pulling",
                  "step": 1, "steps": STEPS, "label": "Скачиваю записи", "epoch": 0,
                  "epochs": args.epochs, "batch": args.batch, "started": started,
                  "updated": started, "error": "", "log_tail": [], "pid": os.getpid(),
                  "ckpt_uploaded": 0, "ckpt_epoch": 0})
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    write_progress(force_tail=False)
    log("runner start job=%s voice=%s name=%r voice_name=%r epochs=%d batch=%d pc=%s ckpt=%s" %
        (args.job_id, args.voice_id, args.name, args.voice_name, args.epochs, args.batch, pc_url, ckpt_base))

    # heartbeat: refresh progress.json every 5 s (<= 10 s requirement)
    stop_hb = threading.Event()

    def heartbeat():
        while not stop_hb.wait(5):
            if is_cancelled():
                kill_child()
            write_progress()

    hb = threading.Thread(target=heartbeat, daemon=True)
    hb.start()
    uploader: CkptUploader | None = None

    try:
        # (a) restore the latest checkpoint from the PC into runs/<name>/ (resume
        # on a new T4 after the previous VM died or ran out of time)
        if not args.no_ckpt_pull:
            set_state(state="pulling", step=1, label="Проверяю чекпоинт на ПК")
            try:
                res = pull_ckpt(pc_url, args.job_id, run_dir, args.name, receiver_url=ckpt_base)
                if res.get("pulled"):
                    set_state(epoch=int(res.get("epoch") or 0),
                              label="Продолжаю обучение с последнего чекпоинта (эпоха %d)" % int(res.get("epoch") or 0))
            except KeyboardInterrupt:
                raise
            except Exception as exc:  # noqa: BLE001
                log("ckpt: pull failed (starting from scratch): %r" % (exc,))
        if is_cancelled():
            raise KeyboardInterrupt()

        # (b) dataset
        pull_dataset(args.manifest_url, args.dataset_base_url, dataset_dir)
        set_state(state="running", step=1, label="Очистка и нарезка аудио", error="")

        # checkpoint uploader: only while the trainer runs
        uploader = CkptUploader(run_dir, args.job_id, args.name, ckpt_base, interval=args.ckpt_interval)
        uploader.start()

        # (c)+(d) train with OOM retry
        batch = int(args.batch)
        gpu_cache = True
        rc = -1
        oom = False
        for attempt in range(MAX_OOM_RETRIES + 1):
            if is_cancelled():
                raise KeyboardInterrupt()
            for stale in (out_dir,):
                if stale.exists():
                    shutil.rmtree(stale, ignore_errors=True)
            rc, oom, _, _ = run_trainer(args, run_dir, out_dir, batch, gpu_cache, attempt, uploader=uploader)
            if is_cancelled():
                raise KeyboardInterrupt()
            if rc == 0 and not oom:
                # standard_train exits 0 even when its worker died; verify the export exists
                if (out_dir / "voice.onnx").is_file() and (out_dir / "meta.json").is_file():
                    break
                oom = True  # treat a silent early stop as retryable memory pressure
            if not oom or batch <= 1:
                break
            if attempt == MAX_OOM_RETRIES:
                break
            batch = max(1, batch // 2)
            gpu_cache = False
            set_state(state="running", batch=batch,
                      label="Не хватило памяти GPU — уменьшаю batch до %d и повторяю" % batch)
            log("OOM detected; retrying with batch=%d, gpu_cache=False" % batch)
            time.sleep(3)
        if is_cancelled():
            raise KeyboardInterrupt()
        if not ((out_dir / "voice.onnx").is_file() and (out_dir / "meta.json").is_file()):
            tail = C.tail_text(JOB_DIR / "train.log", 15)
            raise RuntimeError("training failed (rc=%d, oom=%s); last log: %s" %
                               (rc, oom, " | ".join(tail[-6:]) if tail else "no train.log"))

        # trainer is done: stop checkpoint uploads before exporting the voice
        uploader.stop()
        uploader.join(timeout=5)

        # (e) export post-processing + zip + upload
        set_state(state="exporting", step=5, label="Экспорт голоса", epoch=args.epochs)
        post_process_export(out_dir, args.voice_id, args.voice_name)
        size = zip_voice(out_dir, zip_path)
        log("voice.zip: %.1f MB" % (size / 1e6))
        set_state(state="uploading", step=5, label="Отправляю голос на ПК")
        ok, resp = upload_voice(zip_path, args.upload_url, args.voice_id)
        if ok:
            set_state(state="done", step=5, label="Готово", error="", log_tail=C.tail_text(JOB_DIR / "train.log", 15))
            log("DONE: uploaded %s.zip (%d bytes)" % (args.voice_id, size))
        else:
            set_state(state="done_upload_failed", step=5, label="Голос обучен, но не отправлен на ПК",
                      error="upload failed: %s" % resp[:300])
            log("DONE_UPLOAD_FAILED: %s" % resp[:300])
        return 0
    except KeyboardInterrupt:
        CANCEL.set()
        kill_child()
        set_state(state="cancelled", label="Отменено", error="cancelled",
                  log_tail=C.tail_text(JOB_DIR / "train.log", 15))
        log("CANCELLED")
        return 0
    except Exception as exc:  # noqa: BLE001
        if is_cancelled():
            set_state(state="cancelled", label="Отменено", error="cancelled",
                      log_tail=C.tail_text(JOB_DIR / "train.log", 15))
            return 0
        tb = traceback.format_exc()[-1500:]
        log("FAILED: %r\n%s" % (exc, tb))
        set_state(state="failed", label="Ошибка", error="%s: %s" % (type(exc).__name__, exc),
                  log_tail=C.tail_text(JOB_DIR / "train.log", 15))
        return 1
    finally:
        if uploader is not None:
            uploader.stop()
            try:
                uploader.join(timeout=5)
            except Exception:  # noqa: BLE001
                pass
        stop_hb.set()
        hb.join(timeout=2)
        kill_child()
        try:
            (JOB_DIR / "train.pid").unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    sys.exit(main())
