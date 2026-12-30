# -*- coding: utf-8 -*-
"""Train one RVC v2 48 kHz voice for Mimicore/this pipeline on a Colab T4 runtime.

Started detached by `rvc_train.sh start`:
    nohup python3 -u /content/train/train_runner.py \
        --job-id JOB --voice-id VOICE --name smoke --voice-name "Мой голос" \
        --epochs 250 --batch 8 \
        --manifest-url http://127.0.0.1:19000/rvc-cloud/train_jobs/JOB/dataset_manifest.json \
        --dataset-base-url http://127.0.0.1:19000/rvc-cloud/train_jobs/JOB/dataset \
        --upload-url http://127.0.0.1:19002/upload \
        --engine /content/train/engine --jobs /content/train/jobs

Job dir layout:
    /content/train/jobs/<job_id>/{dataset,runs,out,progress.json,train.log,voice.zip,train.pid,cancel}

Steps:
  a) pull dataset files listed in dataset_manifest.json (skip matching sizes)
  b) run tools/mimicore_train.py with the engine venv python (cwd=applio)
  c) on OOM retry with batch//2 and --no-gpu-cache, up to 2 retries
  d) post-process out/: meta.json (source=rvc-cloud-trainer, name=<voice-name>),
     rvc.json (Mimicore-compatible), verify voice.onnx/index.npy/reference.wav,
     zip 5 files -> voice.zip, POST to upload-url?name=<voice_id>.zip (retry 3)
  e) errors -> state=failed + short error + train.log tail
  f) SIGTERM or <job>/cancel file -> state=cancelled, child killed

progress.json (atomic tmp+rename, refreshed at least every 5 s):
    {"job_id","voice_id","state","step","steps","label","epoch","epochs","batch",
     "started","updated","error","log_tail","pid"}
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
}
JOB_DIR = Path(".")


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
def run_trainer(args, dataset_dir: Path, runs_dir: Path, out_dir: Path, batch: int,
                gpu_cache: bool, attempt: int) -> tuple[int, bool, str, int]:
    """Run mimicore_train.py once. Returns (rc, oom, log_text, last_epoch)."""
    tools = Path(args.engine) / "tools"
    vpy = Path(args.engine) / "venv" / "bin" / "python"
    applio = Path(args.engine) / "applio"
    train_log = JOB_DIR / "train.log"
    log("starting mimicore_train (attempt %d, batch=%d, epochs=%d, gpu_cache=%s)" %
        (attempt, batch, args.epochs, gpu_cache))
    cmd = [str(vpy), "-u", str(tools / "mimicore_train.py"),
           "--name", args.name, "--dataset", str(dataset_dir), "--runs", str(runs_dir),
           "--out", str(out_dir), "--epochs", str(args.epochs), "--batch", str(batch),
           "--basis", "titan", "--tools", str(tools), "--owner", args.voice_id]
    if not gpu_cache:
        cmd.append("--no-gpu-cache")
    env = dict(os.environ, PYTHONUNBUFFERED="1", MPLBACKEND="Agg",
               APPLIO_LOGS_ROOT=str(runs_dir))
    # OOM retry: continue from the last saved checkpoint when one exists,
    # otherwise start clean.
    has_ckpt = any(runs_dir.glob("%s_*e_*s.pth" % args.name))
    if not has_ckpt and attempt == 0:
        cmd.append("--fresh")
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
        last_epoch = 0
        last_step = 1
        last_label = STATE["label"]
        buf = ""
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
    return rc, oom, "", last_epoch


def post_process_export(out_dir: Path, voice_id: str, voice_name: str) -> None:
    """Write meta.json/rvc.json Mimicore-style and verify the export."""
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
    # reference.wav: mimicore_train does not create it; use first 30 s of the
    # dataset's first wav (same rule as Mimicore's export_voice.py).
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
    ap.add_argument("--name", required=True, help="training run name (mimicore_train --name)")
    ap.add_argument("--voice-name", default="", help="display name for meta.json")
    ap.add_argument("--epochs", type=int, default=250)
    ap.add_argument("--batch", type=int, default=8)
    ap.add_argument("--manifest-url", required=True)
    ap.add_argument("--dataset-base-url", required=True)
    ap.add_argument("--upload-url", required=True)
    ap.add_argument("--engine", default=C.DEFAULT_ENGINE)
    ap.add_argument("--jobs", default=C.DEFAULT_JOBS)
    args = ap.parse_args(argv)

    global JOB_DIR
    JOB_DIR = Path(args.jobs) / args.job_id
    dataset_dir = JOB_DIR / "dataset"
    runs_dir = JOB_DIR / "runs"
    out_dir = JOB_DIR / "out"
    zip_path = JOB_DIR / "voice.zip"
    JOB_DIR.mkdir(parents=True, exist_ok=True)
    runs_dir.mkdir(parents=True, exist_ok=True)

    (JOB_DIR / "cancel").unlink(missing_ok=True)
    (JOB_DIR / "train.pid").write_text(str(os.getpid()), encoding="utf-8")
    started = C.now()
    STATE.update({"job_id": args.job_id, "voice_id": args.voice_id, "state": "pulling",
                  "step": 1, "steps": STEPS, "label": "Скачиваю записи", "epoch": 0,
                  "epochs": args.epochs, "batch": args.batch, "started": started,
                  "updated": started, "error": "", "log_tail": [], "pid": os.getpid()})
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    write_progress(force_tail=False)
    log("runner start job=%s voice=%s name=%r voice_name=%r epochs=%d batch=%d" %
        (args.job_id, args.voice_id, args.name, args.voice_name, args.epochs, args.batch))

    # heartbeat: refresh progress.json every 5 s (<= 10 s requirement)
    stop_hb = threading.Event()

    def heartbeat():
        while not stop_hb.wait(5):
            if is_cancelled():
                kill_child()
            write_progress()

    hb = threading.Thread(target=heartbeat, daemon=True)
    hb.start()

    try:
        # (a) dataset
        pull_dataset(args.manifest_url, args.dataset_base_url, dataset_dir)
        set_state(state="running", step=1, label="Очистка и нарезка аудио", error="")

        # (b)+(c) train with OOM retry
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
            rc, oom, _, _ = run_trainer(args, dataset_dir, runs_dir, out_dir, batch, gpu_cache, attempt)
            if is_cancelled():
                raise KeyboardInterrupt()
            if rc == 0 and not oom:
                # mimicore_train exits 0 even when its worker died; verify the export exists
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

        # (d) export post-processing + zip + upload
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
        stop_hb.set()
        hb.join(timeout=2)
        kill_child()
        try:
            (JOB_DIR / "train.pid").unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    sys.exit(main())
