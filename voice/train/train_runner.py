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
  * Applio runs with save_only_latest=True: its G_/D_ pair always has the SAME
    names (G_2333333.pth / D_2333333.pth, ~430-450 MB each with optimizer state)
    and is overwritten in place every save_every epochs.  The per-epoch export
    weights <name>_<epoch>e_<step>s.pth (~60 MB, new file per save) carry the
    epoch; standard_train.py ticks Best-checkpoint selection needs those weights
    + eval/ tensorboard events + the index, and the index/f0_voiced are rebuilt
    on continue (applio clears sliced_audios/f0/extracted, standard_train.py
    re-extracts).
  * The PC keeps the latest checkpoint set in voice/train_jobs/<job_id>/ckpt/
    under GENERATION-SPECIFIC names: gen<epoch>_<step>__G.pth / __D.pth / __w.pth
    + config.json/model_info.json/training_data.json/standard_owner.json,
    published by manifest.json (written AFTER all big files), then epoch.txt.
    The receiver prunes older generations (keeps current + previous).  Files are
    copied to a stable staging snapshot only when the G/D/weight sizes did not
    change for CKPT_STAGING_SECS, so a file the trainer is still writing is
    never uploaded.  Uploads are allocated at most once per --ckpt-interval
    seconds (default 90; 0 disables), the first after ~3 s, and one final
    synchronous attempt runs when the trainer finishes (before voice.zip).
  * Before launching standard_train.py the runner PULLS the manifest from the PC
    and restores canonical names into runs/<name>/ (G_2333333.pth, D_2333333.pth,
    <name>_<e>e_<s>s.pth, config.json, ...), then starts the trainer WITHOUT
    --fresh when any checkpoint exists.  A local run dir that already continued
    PAST the PC generation (same-VM restart) is never rolled back: only missing
    small files are pulled.  Old-format PC checkpoints (G_2333333.pth +
    <name>_<e>e_<s>s.pth + epoch.txt, no manifest) are still accepted if
    complete (epoch.txt + G + D present, G not newer than the weight).
  * Uploads go to the PC's 19002 receiver (POST /train_ckpt?job_id=..&name=..)
    with curl --data-binary @file (proven on 430-450 MB .pth over the tunnel;
    http.client streaming is the fallback when curl is missing).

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
# Applio is run with save_only_latest=True, so its generator/discriminator pair
# always has the SAME names (G_2333333.pth / D_2333333.pth, ~430-450 MB each with
# optimizer state) and is overwritten in place every save_every epochs.  The
# per-epoch export weights <name>_<epoch>e_<step>s.pth (~60 MB) carry the epoch
# number and tell us which generation is on disk; the best-checkpoint selector
# needs those weights + eval/ tensorboard events + the index on resume.
#
# Because G_/D_ names never change, the PC copy is stored under a
# GENERATION-SPECIFIC name ("gen<epoch>_<step>__G.pth"/"...__D.pth") and a small
# `manifest.json` names the current complete generation.  A new VM reads the
# manifest and renames the files back to the canonical names (G_2333333.pth ...)
# that Applio expects.  The epoch note is uploaded last.
CKPT_WEIGHT_RE = re.compile(r"^(?P<name>.+)_(?P<epoch>\d+)e_(?P<step>\d+)s\.pth$")
CKPT_SMALL_FILES = ("config.json", "model_info.json", "training_data.json", "standard_owner.json", "epoch.txt")
CKPT_NOTE = "epoch.txt"
CKPT_NOTE_RE = re.compile(r"^epoch=(\d+)/(\d+)\s+job=(\S+)")
CKPT_MANIFEST = "manifest.json"
CKPT_PULL_ORDER = ("config.json", "model_info.json", "training_data.json", "standard_owner.json")
CKPT_STAGING_SECS = 2.0     # a file must keep the same size this long to count as finished
CKPT_HTTP_TIMEOUT = 600.0   # min seconds per upload request (big .pth over the tunnel)
CKPT_MIN_RATE_MBPS = 0.6    # timeout budget grows with file size: 817 MB D_* takes 3-10 min
CKPT_BACKOFF_BASE = 5.0     # retry delay after a failed upload (doubles, capped at 60 s)
CKPT_FIRST_DELAY = 3.0      # seconds before the first upload attempt after training starts


def ckpt_timeout_for(path: Path) -> float:
    """Per-request timeout: at least CKPT_HTTP_TIMEOUT, and enough for the file
    at CKPT_MIN_RATE_MBPS (an 817 MB D_*.pth over a busy tunnel needs > 5 min;
    a fixed 300 s cap aborted D_ uploads halfway)."""
    try:
        mb = Path(path).stat().st_size / 1e6
    except OSError:
        mb = 0.0
    return max(CKPT_HTTP_TIMEOUT, 120.0 + mb / CKPT_MIN_RATE_MBPS)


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
# reverse SSH tunnel).  Checkpoint uploads use curl (it streams the body with
# Content-Length and is proven on real 430-450 MB .pth files); http.client is
# the fallback when curl is missing; urllib is used for small GETs and pulls.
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


def _post_file_curl(url: str, path: Path, timeout: float = CKPT_HTTP_TIMEOUT) -> dict:
    """POST raw file bytes with curl --data-binary @file; returns parsed JSON."""
    r = subprocess.run(["curl", "-sS", "-m", str(int(timeout)), "-X", "POST",
                        "--data-binary", "@" + str(path), "-H", "Content-Type: application/octet-stream",
                        url], capture_output=True, text=True, timeout=timeout + 20)
    out = (r.stdout or "").strip()
    err = (r.stderr or "").strip()
    try:
        obj = json.loads(out)
    except Exception:  # noqa: BLE001
        obj = None
    if r.returncode == 0 and isinstance(obj, dict) and obj.get("ok"):
        return obj
    raise IOError("curl rc=%d resp=%s err=%s" % (r.returncode, out[:200], err[:120]))


def _post_file_httpclient(url: str, path: Path, timeout: float = CKPT_HTTP_TIMEOUT) -> dict:
    """POST raw file bytes streaming over an explicit Content-Length (http.client)."""
    import http.client

    u = urllib.parse.urlparse(url)
    target = (u.path or "/") + ("?" + u.query if u.query else "")
    size = path.stat().st_size
    conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout)
    try:
        conn.putrequest("POST", target, skip_accept_encoding=True)
        conn.putheader("Content-Type", "application/octet-stream")
        conn.putheader("Content-Length", str(size))
        conn.putheader("User-Agent", "RVC-Colab-Trainer/1.0")
        conn.putheader("Connection", "close")
        conn.endheaders()
        with open(path, "rb") as f:
            while True:
                if is_cancelled():
                    raise KeyboardInterrupt()
                block = f.read(1 << 20)
                if not block:
                    break
                conn.send(block)
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", "replace")
        try:
            obj = json.loads(body)
        except Exception:  # noqa: BLE001
            obj = None
        if resp.status == 200 and isinstance(obj, dict) and obj.get("ok"):
            return obj
        raise IOError("HTTP %d: %s" % (resp.status, body[:200]))
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def http_post_file(url: str, path: Path, timeout: float = CKPT_HTTP_TIMEOUT, tries: int = 3) -> dict:
    """POST raw file bytes to the PC receiver. Returns the parsed JSON reply.

    curl first (proven on 450 MB .pth over the tunnel), http.client streaming as
    fallback when curl is unavailable.  Retries `tries` times with backoff.
    Raises IOError when every attempt failed.
    """
    path = Path(path)
    have_curl = shutil.which("curl") is not None
    last = None
    for attempt in range(1, max(1, tries) + 1):
        if is_cancelled():
            raise KeyboardInterrupt()
        try:
            if have_curl:
                return _post_file_curl(url, path, timeout=timeout)
            return _post_file_httpclient(url, path, timeout=timeout)
        except KeyboardInterrupt:
            raise
        except Exception as exc:  # noqa: BLE001
            last = exc
        if attempt < max(1, tries):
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
# checkpoint set selection (shared by pull + upload; unit testable)
# --------------------------------------------------------------------------- #
def _chan_key(path: Path) -> tuple:
    """Sort key: numeric epoch/step suffix when present, else mtime/name."""
    m = CKPT_WEIGHT_RE.match(path.name)
    if m:
        return (1, int(m.group("epoch")), int(m.group("step")), path.name)
    return (0, 0, 0, path.name)


def _newest(directory: Path, pattern: str) -> Path | None:
    try:
        files = [p for p in directory.glob(pattern) if p.is_file() and p.stat().st_size > 0]
    except OSError:
        return None
    if not files:
        return None
    files.sort(key=lambda p: (p.stat().st_mtime, p.name))
    return files[-1]


def _suffix_numbers(p: Path) -> tuple[int, int]:
    """(epoch, step) from a per-epoch weight name, else (0, last-number)."""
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


def _gen_stem(epoch: int, step: int) -> str:
    return "gen%05d_%04d" % (int(epoch), int(step))


def select_ckpt_files(run_dir: Path, prev: dict | None = None,
                      staging_secs: float = CKPT_STAGING_SECS) -> tuple[dict, dict]:
    """Choose the latest complete checkpoint generation in the run dir.

    Returns (files, meta):
      files: {"gen": stem, "G": Path, "D": Path, "weight": Path|None, "small": [Path,...]}
      meta : {"epoch", "step", "gen": (epoch, step), "stem", "signature"}
    A generation is accepted only when its G_/D_ pair (and the weight file, when
    present) kept the same size+mtime for `staging_secs` — i.e. the trainer is not
    writing them right now — and its epoch is newer than `prev`'s.
    """
    run_dir = Path(run_dir)
    empty_meta = {"epoch": 0, "step": 0, "names": {}, "signature": ""}
    out: dict = {"small": []}
    for fn in CKPT_SMALL_FILES:
        if fn == CKPT_NOTE:
            continue
        p = run_dir / fn
        if p.is_file() and p.stat().st_size > 0:
            out["small"].append(p)
    g = _newest(run_dir, "G_*.pth")
    d = _newest(run_dir, "D_*.pth")
    if g is None or d is None:
        return out, empty_meta
    weight = None
    for p in sorted(run_dir.glob("*.pth"), key=_chan_key):
        if CKPT_WEIGHT_RE.match(p.name) and p.is_file() and p.stat().st_size > 0 and p not in (g, d):
            weight = p
    # generation identity: the per-epoch weight file carries epoch/step; the G/D
    # pair is overwritten in place (G_2333333.pth) so its own name is no guide.
    if weight is not None:
        gen = _suffix_numbers(weight)
    else:
        ge, de = _suffix_numbers(g), _suffix_numbers(d)
        gen = (max(ge[0], de[0]), max(ge[1], de[1]))
        if gen[0] == 0:
            # no numbered weight yet: fall back to mtime (seconds) so a newer G/D
            # pair still counts as a new generation
            gen = (0, int(max(g.stat().st_mtime, d.stat().st_mtime)))
    if gen[0] <= 0 and prev is not None and prev.get("gen"):
        return out, empty_meta
    if prev is not None and prev.get("gen") is not None and prev["gen"] >= gen:
        return {"small": out["small"]}, empty_meta
    watched = [g, d] + ([weight] if weight is not None else [])
    before = {}
    try:
        for p in watched:
            st = p.stat()
            before[p] = (st.st_size, st.st_mtime_ns)
    except OSError:
        return out, empty_meta
    if staging_secs > 0:
        time.sleep(staging_secs)
    try:
        for p in watched:
            st = p.stat()
            if (st.st_size, st.st_mtime_ns) != before[p]:
                return out, empty_meta
    except OSError:
        return out, empty_meta
    out.update(G=g, D=d, weight=weight, gen=gen, stem=_gen_stem(*gen))
    names = {"G": [g.name, g.stat().st_size], "D": [d.name, d.stat().st_size]}
    if weight is not None:
        names["weight"] = [weight.name, weight.stat().st_size]
    for p in out["small"]:
        names["small:" + p.name] = [p.name, p.stat().st_size]
    meta = {"epoch": gen[0], "step": gen[1], "gen": gen, "stem": out["stem"], "names": names,
            "signature": "|".join("%s:%s:%s" % (k, v[0], v[1]) for k, v in sorted(names.items()))}
    return out, meta


# --------------------------------------------------------------------------- #
# checkpoint pull (at start, before the trainer) + upload (during training)
# --------------------------------------------------------------------------- #
def _receiver_base(pc_url: str) -> str:
    """19002 receiver root derived from the 19000 static root (or an explicit URL)."""
    return re.sub(r":19000(?=/|$)", ":19002", pc_url.rstrip("/"))


def _pc_ckpt_name(kind: str, stem: str, src_name: str) -> str:
    """Generation-specific name on the PC (so a half-written new pair never
    replaces the last complete one): gen00040_01234__G.pth / ...__D.pth / ...__w.pth."""
    if kind in ("G", "D"):
        return "%s__%s.pth" % (stem, kind)
    if kind == "weight":
        return "%s__w.pth" % stem
    return src_name


def _local_ckpt_epoch(run_dir: Path, name: str) -> int:
    """Newest epoch saved in a local run dir (from <name>_<e>e_<s>s.pth weights).

    0 when the run dir has no weights.  A weight file is written by Applio AFTER
    the G/D pair of that epoch, so its presence proves that generation's G/D
    files were completely written; a local epoch greater than the PC's means the
    same VM kept training after the last upload and its files must NOT be
    overwritten by the (older) PC set.
    """
    best = 0
    try:
        for p in Path(run_dir).glob("%s_*e_*s.pth" % name):
            if CKPT_WEIGHT_RE.match(p.name):
                ep = _suffix_numbers(p)[0]
                if ep > best:
                    best = ep
    except OSError:
        pass
    return best


def pull_ckpt(pc_url: str, job_id: str, run_dir: Path, name: str, receiver_url: str = "") -> dict:
    """Download the latest COMPLETE checkpoint generation from the PC into run_dir.

    The PC stores checkpoints under generation-specific names + manifest.json
    ({"epoch","step","stem","files":[{"kind","name","size","src","dst"}]}).
    Pulled files are restored to the canonical names the trainer expects
    (G_2333333.pth / D_2333333.pth / <run>_<e>e_<s>s.pth / config.json ...).
    A local run dir that already continued PAST the PC generation (same-VM
    restart) is never rolled back: only missing small files are pulled then.
    Returns {"pulled": n, "epoch": e}.
    """
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    pc_url = pc_url.rstrip("/")
    receiver = (receiver_url or _receiver_base(pc_url)).rstrip("/")
    job_rel = "voice/train_jobs/%s/ckpt" % job_id
    local_epoch = _local_ckpt_epoch(run_dir, name)
    manifest = None
    for url in ("%s/train_ckpt?job_id=%s&name=%s" % (receiver, urllib.parse.quote(job_id), CKPT_MANIFEST),
                "%s/%s/%s" % (pc_url, job_rel, CKPT_MANIFEST)):
        try:
            obj = json.loads(http_get_bytes(url, timeout=30.0, tries=2).decode("utf-8", "replace"))
            if isinstance(obj, dict) and isinstance(obj.get("files"), list):
                manifest = obj
                break
        except Exception:  # noqa: BLE001
            continue
    if manifest is None:
        # Backward compatibility with a PC checkpoint written by the previous
        # runner (no manifest): canonical G_2333333.pth / D_2333333.pth +
        # <run>_<e>e_<s>s.pth + config.json + epoch.txt.  Accept it ONLY when
        # epoch.txt exists (the old runner uploaded it last = complete set) and
        # both G and D are present and not older than the weight file (a newer
        # G/D than the weight means the VM died between saving and uploading the
        # next generation -> torn pair, never resume from it).
        found: dict[str, dict] = {}
        try:
            obj = json.loads(http_get_bytes(
                "%s/train_ckpt?job_id=%s" % (receiver, urllib.parse.quote(job_id)), timeout=30.0, tries=2
            ).decode("utf-8", "replace"))
            if isinstance(obj, dict) and obj.get("ok"):
                for e in obj.get("files") or []:
                    if isinstance(e, dict) and e.get("name"):
                        found[str(e["name"])] = e
        except Exception as exc:  # noqa: BLE001
            log("ckpt: old-format listing unavailable: %r" % (exc,))
        if "epoch.txt" not in found or "G_2333333.pth" not in found or "D_2333333.pth" not in found:
            log("ckpt: no usable checkpoint on the PC (fresh job)")
            return {"pulled": 0, "epoch": 0}
        w_old = sorted((n for n in found if CKPT_WEIGHT_RE.match(n)), key=lambda n: _suffix_numbers(Path(n)))
        old_weight = w_old[-1] if w_old else None
        g_m = float(found["G_2333333.pth"].get("mtime") or 0)
        d_m = float(found["D_2333333.pth"].get("mtime") or 0)
        w_m = float(found[old_weight].get("mtime") or 0) if old_weight else 0.0
        # old upload order: G, D, weight, small, note. A G newer than the weight
        # (beyond clock slack) is the next generation's G -> torn pair.
        if old_weight and g_m > w_m + 5.0:
            log("ckpt: old-format pair is torn (G newer than weight %s) — not resuming" % old_weight)
            return {"pulled": 0, "epoch": 0}
        old_files = [("G", "G_2333333.pth", "G_2333333.pth"), ("D", "D_2333333.pth", "D_2333333.pth")]
        if old_weight:
            old_files.append(("weight", old_weight, old_weight))
        for fn in CKPT_PULL_ORDER:
            if fn in found:
                old_files.append(("small", fn, fn))
        pulled = 0
        epoch = _suffix_numbers(Path(old_weight))[0] if old_weight else 0
        if local_epoch > epoch:
            log("ckpt: local run dir is ahead of the PC (epoch %d > %d) — keeping local checkpoints"
                % (local_epoch, epoch))
            old_files = [x for x in old_files if x[0] == "small"]
        for _kind, pname, dst_name in old_files:
            dst = run_dir / dst_name
            size = int(found[pname].get("size") or 0)
            if size > 0 and dst.is_file() and dst.stat().st_size == size:
                continue
            url = "%s/%s/%s" % (pc_url, job_rel, urllib.parse.quote(pname))
            try:
                n = _download_to(url, dst, timeout=600.0, tries=3)
                pulled += 1
                log("ckpt: pulled (old format) %s (%d bytes)" % (pname, n))
            except Exception as exc:  # noqa: BLE001
                log("ckpt: pull (old format) %s failed: %r" % (pname, exc))
        if pulled:
            log("ckpt: restored %d old-format file(s), epoch %d -> %s" % (pulled, epoch, run_dir))
        else:
            log("ckpt: old-format checkpoint already present in %s (epoch %d)" % (run_dir, epoch))
        return {"pulled": pulled, "epoch": max(epoch, local_epoch)}
    pulled = 0
    epoch = int(manifest.get("epoch") or 0)
    if local_epoch > epoch:
        # Same-VM restart: the local run dir already trained past the last PC
        # upload.  Keep its G/D/weights; only fill in missing small files
        # (config.json etc.) that Applio needs.
        log("ckpt: local run dir is ahead of the PC (epoch %d > %d) — keeping local checkpoints, not pulling the old pair"
            % (local_epoch, epoch))
    for ent in manifest.get("files") or []:
        if not isinstance(ent, dict):
            continue
        kind = str(ent.get("kind") or "")
        pname = str(ent.get("name") or "")
        src = str(ent.get("src") or "")
        dst_name = str(ent.get("dst") or "")
        size = int(ent.get("size") or 0)
        if not pname or "/" in pname or "\\" in pname or pname.startswith("."):
            continue
        if not dst_name or "/" in dst_name or "\\" in dst_name or dst_name.startswith("."):
            continue
        if local_epoch > epoch and kind != "small":
            continue
        dst = run_dir / dst_name
        if size > 0 and dst.is_file() and dst.stat().st_size == size:
            continue
        if kind == "weight" and not src:
            src = dst_name
        url = "%s/%s/%s" % (pc_url, job_rel, urllib.parse.quote(pname))
        if not src:
            # a raw small file stored under its own name (config.json, ...)
            src = dst_name
        try:
            n = _download_to(url, dst, timeout=600.0, tries=3)
            pulled += 1
            log("ckpt: pulled %s -> %s (%d bytes)" % (pname, dst_name, n))
        except Exception as exc:  # noqa: BLE001
            log("ckpt: pull %s failed: %r" % (pname, exc))
    if pulled:
        log("ckpt: restored %d file(s), epoch %d -> %s" % (pulled, epoch, run_dir))
    else:
        log("ckpt: nothing to pull (PC generation epoch %d already present)" % epoch)
    return {"pulled": pulled, "epoch": max(epoch, local_epoch)}


class CkptUploader(threading.Thread):
    """Background thread: after each epoch save upload the newest checkpoint set.

    Upload order per generation: G, D, weight, small files, manifest.json, and
    LAST the epoch.txt note.  The manifest is only written after the big files
    are stored, so a resume never sees a half-stored generation; the note is
    informational.  Throttled by `interval` seconds (0 = no uploads).
    """

    def __init__(self, run_dir: Path, job_id: str, name: str, upload_base: str,
                 interval: float = 90.0, first_delay: float = CKPT_FIRST_DELAY):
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
        self._uploading = False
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
        due = time.time() + self.first_delay
        retry = max(2.0, min(10.0, self.interval))
        while not self.stop_evt.is_set():
            now = time.time()
            if now < due:
                if self.wake_evt.wait(min(due - now, 5.0)):
                    self.wake_evt.clear()
                    # a new epoch was announced: upload once a save is complete.
                    # Before the first upload try soon; after one, respect the
                    # throttle interval (so a big .pth upload never starves the
                    # trainer's next epoch).
                    if not self._last_upload or now >= self._last_upload + self.interval:
                        due = now
                continue
            self.wake_evt.clear()
            self._uploading = True
            try:
                ok = self.upload_once()
            except KeyboardInterrupt:
                return
            except Exception as exc:  # noqa: BLE001
                ok = False
                self.last_error = "%r" % (exc,)
                log("ckpt: upload loop error: %r" % (exc,))
            finally:
                self._uploading = False
            now = time.time()
            # uploaded: wait the full interval; nothing ready yet: retry soon
            # (the trainer may still be writing the files of this epoch)
            due = now + (self.interval if ok else retry)

    def flush(self, timeout: float = 45.0) -> bool:
        """Final synchronous upload attempt (trainer finished; keep the last epoch).

        Safe to call after stop()/join(): runs upload_once directly with a hard
        deadline of `timeout` seconds so a dead/slow PC receiver delays the
        voice.zip export by at most that much.  If the periodic thread is still
        mid-upload (a 817 MB D_*.pth takes minutes) this does nothing: the loop
        finishes that generation in the background, and the PC keeps the
        previous manifest (a valid complete generation) until then.
        """
        if self.interval <= 0 or self._uploading:
            return False
        t0 = time.time()
        files, _meta = select_ckpt_files(self.run_dir, prev=self.prev, staging_secs=0.0)
        if not files.get("G") or not files.get("D"):
            return False
        big = [files.get("G"), files.get("D")]
        if files.get("weight") is not None:
            big.append(files["weight"])
        # Large real checkpoints (G_ 430 MB, D_ 817 MB) take minutes over the
        # tunnel: flushing them synchronously would hold the finished voice
        # hostage, so the periodic background uploader keeps handling those.
        # Small generations (e.g. the fake trainer in tests, or the last tiny
        # epoch) are flushed here so the PC gets the final epoch before exit.
        if any(p is not None and p.stat().st_size > 8 * 1024 * 1024 for p in big):
            return False
        try:
            return self.upload_once(http_timeout=min(30.0, max(5.0, timeout - (time.time() - t0))), tries=1)
        except Exception as exc:  # noqa: BLE001
            self.last_error = "%r" % (exc,)
            log("ckpt: final upload error: %r" % (exc,))
            return False

    def _post(self, name: str, path: Path, http_timeout: float = 0.0, tries: int = 0) -> dict:
        url = "%s/train_ckpt?job_id=%s&name=%s" % (
            self.upload_base, urllib.parse.quote(self.job_id), urllib.parse.quote(name))
        to = float(http_timeout or ckpt_timeout_for(path))
        return http_post_file(url, path, timeout=to, tries=int(tries or 3))

    def upload_once(self, http_timeout: float = 0.0, tries: int = 0) -> bool:
        """Upload the newest complete checkpoint generation (if any).

        http_timeout/tries, when given, cap the per-request timeout and retries
        (used by flush() so a dead PC receiver delays the voice.zip export by at
        most its deadline).  Normally the timeout scales with file size
        (ckpt_timeout_for) because an 817 MB D_*.pth takes several minutes.
        """
        files, meta = select_ckpt_files(self.run_dir, prev=self.prev)
        if not files.get("G") or not files.get("D"):
            return False
        sig = meta.get("signature") or ""
        if sig and self.prev and sig == self.prev.get("signature"):
            return False
        t0 = time.time()
        to = float(http_timeout or 0.0)
        tr = int(tries or 0)
        stem = files["stem"]
        sent_names = self._sent.setdefault(sig, set())
        sent: list[tuple[str, int]] = []
        manifest_files: list[dict] = []

        def _put(kind: str, p: Path, dst_name: str) -> None:
            pc_name = _pc_ckpt_name(kind, stem, p.name)
            if pc_name not in sent_names:
                obj = self._post(pc_name, p, to, tr)
                sent_names.add(pc_name)
                sent.append((pc_name, int(obj.get("size") or p.stat().st_size)))
            manifest_files.append({"kind": kind, "name": pc_name, "size": p.stat().st_size,
                                   "src": p.name, "dst": dst_name})

        _put("G", files["G"], "G_2333333.pth")
        _put("D", files["D"], "D_2333333.pth")
        if files.get("weight") is not None:
            _put("weight", files["weight"], files["weight"].name)
        for p in files.get("small", []):
            if p.name in sent_names:
                manifest_files.append({"kind": "small", "name": p.name, "size": p.stat().st_size,
                                       "src": p.name, "dst": p.name})
                continue
            try:
                self._post(p.name, p, min(to or 60.0, 60.0), min(tr or 2, 2))
                sent_names.add(p.name)
                manifest_files.append({"kind": "small", "name": p.name, "size": p.stat().st_size,
                                       "src": p.name, "dst": p.name})
            except Exception as exc:  # noqa: BLE001
                log("ckpt: small file %s not uploaded: %r" % (p.name, exc))
        # manifest: published only after every big file of the generation is on
        # the PC, so a resume can trust it (the G/D pair is stored under
        # generation-specific names and never overwritten in place)
        manifest = {"job_id": self.job_id, "epoch": int(meta.get("epoch") or 0),
                    "step": int(meta.get("step") or 0), "stem": stem,
                    "files": manifest_files, "updated": time.time()}
        mpath = self.run_dir / CKPT_MANIFEST
        try:
            mpath.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            self._post(CKPT_MANIFEST, mpath, min(to or 60.0, 60.0), min(tr or 2, 2))
        except Exception as exc:  # noqa: BLE001
            log("ckpt: manifest not uploaded: %r" % (exc,))
            return False
        # the epoch note goes LAST (informational: "epoch=N/M job=..")
        note = "epoch=%d/%d job=%s updated=%.0f\n" % (
            int(meta.get("epoch") or 0), int(STATE.get("epochs") or 0), self.job_id, time.time())
        npath = self.run_dir / CKPT_NOTE
        try:
            npath.write_text(note, encoding="utf-8")
            self._post(CKPT_NOTE, npath, min(to or 60.0, 60.0), min(tr or 2, 2))
        except Exception as exc:  # noqa: BLE001
            log("ckpt: note not uploaded: %r" % (exc,))
        self.prev = meta
        self.uploaded += 1
        self.epoch = int(meta.get("epoch") or 0)
        self._last_upload = time.time()
        set_state(ckpt_uploaded=self.uploaded, ckpt_epoch=self.epoch)
        mb = sum(sz for _n, sz in sent) / 1e6
        log("ckpt: uploaded epoch %d (%s, %.0f MB in %.0fs)" %
            (self.epoch, ", ".join(n for n, _s in sent) or "manifest only", mb, time.time() - t0))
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
                                # A save lands on disk just before/at the epoch
                                # line; poke the uploader so the checkpoint is
                                # pushed as soon as the same file size is seen
                                # twice (staging_secs), throttled by interval.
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
        # On a REAL resume (checkpoint pulled) the run dir already has G_/D_ from
        # the PC; the trainer continues from the next epoch.  When a previous
        # runner in the SAME dir (VM did not die) left a run behind, standard_train
        # also continues; only a truly new job passes --fresh.  A fresh training
        # of the same voice name must come from a NEW job id (new empty job dir),
        # so old checkpoints can never leak into a new voice.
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

        # trainer is done.  Ask the periodic uploader to stop; if it is idle the
        # thread exits now and a final synchronous attempt stores the last
        # completed epoch.  If it is mid-upload (a 817 MB D_*.pth takes minutes)
        # the in-flight request cannot be cancelled: it continues in the
        # background while the voice is exported, and we wait for it (bounded)
        # before exiting.  The manifest is published last, so until then the PC
        # keeps the previous complete generation.
        uploader.stop()
        uploader.join(timeout=8)
        if not uploader.is_alive():
            if uploader.flush():
                log("ckpt: final checkpoint set uploaded (epoch %d)" % uploader.epoch)
        else:
            log("ckpt: final checkpoint upload in progress; voice export continues")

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
        # let an in-flight final checkpoint upload finish (bounded) so the last
        # epoch's manifest reaches the PC before this process exits; a slow or
        # dead PC must not hold the finished voice hostage (the previous manifest
        # stays valid meanwhile)
        if uploader is not None and uploader.is_alive():
            uploader.join(timeout=120)
            if uploader.is_alive():
                log("ckpt: final upload still running at exit — the previous manifest stays valid")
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
                uploader.join(timeout=15)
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
