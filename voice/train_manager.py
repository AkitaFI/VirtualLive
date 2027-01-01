# -*- coding: utf-8 -*-
"""Voice training manager (PC side) for VirtualLive.

Prepares a dataset folder from user recordings, starts training on the Colab
T4 runtime (colab-cli via colab_runtime.py), polls progress and imports the
finished voice into the local voice library.

Layout of a job:
    voice/train_jobs/<job_id>/
        job.json                 {"job_id","voice_id","name","epochs","batch","quality","created"}
        dataset/<name>.wav       16-bit mono WAV at 48 kHz
        dataset_manifest.json    [{"name": "...", "size": 123}, ...]
        train.log                local log of the launcher-side actions

Trained voice comes back as voice/voices_incoming/<voice_id>.zip
(uploaded by the runtime over the reverse tunnel to 19002) and is imported
with voices.import_voice().
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import colab_runtime as wc  # noqa: E402

WS = os.path.dirname(HERE)
JOBS = os.environ.get("RVC_TRAIN_JOBS") or os.path.join(HERE, "train_jobs")
INCOMING = os.environ.get("RVC_VOICES_INCOMING") or os.path.join(HERE, "voices_incoming")
LOGS = os.path.join(HERE, "logs")
CLOUD_URL = "http://127.0.0.1:8788"
LOCAL_URL = "http://127.0.0.1:8767"
SESSION = os.environ.get("RVC_COLAB_SESSION", "rvc")
AUDIO_EXT = (".wav", ".flac", ".mp3", ".ogg", ".m4a", ".aac", ".opus", ".webm")

# RVC training quality presets. Times are rough guides for a T4 and a
# 5-20 minute dataset; the UI also shows the measured ETA once training starts.
QUALITY = {
    "quick": {"label": "Быстрый тест", "epochs": 60, "note": "≈10–25 мин на T4"},
    "good": {"label": "Хорошо (рекомендуется)", "epochs": 150, "note": "≈30–60 мин на T4"},
    "best": {"label": "Максимум", "epochs": 250, "note": "≈1–2 ч на T4"},
    "custom": {"label": "Своё число эпох", "epochs": 150, "note": "укажите сами"},
}
QUALITY_ORDER = ("quick", "good", "best", "custom")


# --------------------------------------------------------------------------- #
# audio helpers (PC side: soundfile + soxr/scipy)
# --------------------------------------------------------------------------- #
def _import_audio():
    import numpy as np
    import soundfile as sf
    return np, sf


def resample_to(x, sr: int, target: int = 48000):
    import numpy as np
    if sr == target:
        return x
    try:
        import soxr
        return soxr.resample(np.asarray(x, dtype=np.float32), sr, target)
    except Exception:
        from scipy.signal import resample_poly
        from math import gcd
        g = gcd(int(sr), int(target))
        return resample_poly(np.asarray(x, dtype=np.float32), int(target) // g, int(sr) // g).astype(np.float32)


def load_mono(path: str):
    """Read any supported audio file -> (float32 mono, rate)."""
    np, sf = _import_audio()
    x, sr = sf.read(path, dtype="float32", always_2d=False)
    if getattr(x, "ndim", 1) > 1:
        x = x.mean(axis=1)
    x = np.asarray(x, dtype=np.float32).reshape(-1)
    return x, int(sr)


def write_wav(path: str, x, sr: int = 48000) -> None:
    _np, sf = _import_audio()
    import numpy as np
    y = np.clip(np.asarray(x, dtype=np.float32).reshape(-1), -0.999, 0.999)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    sf.write(path, y, int(sr), subtype="PCM_16")


def audio_stats(path: str) -> dict:
    """duration, peak, rms, crude speech fraction (energy VAD)."""
    np, _sf = _import_audio()
    try:
        x, sr = load_mono(path)
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}
    dur = x.size / max(1, sr)
    if x.size == 0:
        return {"duration": 0.0, "peak": 0.0, "rms": 0.0, "speech_s": 0.0}
    peak = float(np.abs(x).max())
    rms = float(np.sqrt(np.mean(x * x)))
    # energy VAD: frames of 20 ms, active if above max(-45 dBFS, p95-25 dB)
    fl = max(1, int(sr * 0.02))
    n = x.size // fl
    speech_s = 0.0
    if n >= 3:
        fr = x[: n * fl].reshape(n, fl)
        db = 20 * np.log10(np.sqrt(np.mean(fr * fr, axis=1)) + 1e-9)
        thr = max(-45.0, float(np.percentile(db, 95)) - 25.0)
        speech_s = float((db > thr).sum()) * fl / sr
    return {"duration": round(dur, 1), "peak": round(peak, 3), "rms": round(rms, 4),
            "speech_s": round(speech_s, 1)}


def normalize_audio(x, target_peak: float = 0.89, max_gain: float = 4.0):
    import numpy as np
    peak = float(np.abs(x).max()) if x.size else 0.0
    if peak < 1e-5:
        return x
    gain = min(target_peak / peak, max_gain)
    return np.clip(x * gain, -0.999, 0.999)


# --------------------------------------------------------------------------- #
# job management
# --------------------------------------------------------------------------- #
def new_job_id(voice_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", voice_id) + "_" + time.strftime("%Y%m%d_%H%M%S")


def job_dir(job_id: str) -> str:
    return os.path.join(JOBS, job_id)


def dataset_dir(job_id: str) -> str:
    return os.path.join(job_dir(job_id), "dataset")


def write_json_atomic(path: str, obj) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_json(path: str, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def next_dataset_name(job_id: str) -> str:
    d = dataset_dir(job_id)
    os.makedirs(d, exist_ok=True)
    n = 0
    while True:
        name = "%03d.wav" % n
        if not os.path.exists(os.path.join(d, name)):
            return name
        n += 1


def add_audio_file(job_id: str, src_path: str, normalize: bool = True) -> dict:
    """Convert one audio file into the job dataset. Returns stats incl. saved name."""
    x, sr = load_mono(src_path)
    x = resample_to(x, sr, 48000)
    if normalize:
        x = normalize_audio(x)
    name = next_dataset_name(job_id)
    dst = os.path.join(dataset_dir(job_id), name)
    write_wav(dst, x, 48000)
    st = audio_stats(dst)
    st.update(name=name, size=os.path.getsize(dst), source=os.path.basename(src_path))
    write_manifest(job_id)
    return st


def add_recording(job_id: str, audio, sr: int, normalize: bool = True) -> dict:
    """Save a freshly recorded array as the next dataset file."""
    x = resample_to(audio, sr, 48000)
    if normalize:
        x = normalize_audio(x)
    name = next_dataset_name(job_id)
    dst = os.path.join(dataset_dir(job_id), name)
    write_wav(dst, x, 48000)
    st = audio_stats(dst)
    st.update(name=name, size=os.path.getsize(dst), source="запись с микрофона")
    write_manifest(job_id)
    return st


def write_manifest(job_id: str) -> list:
    d = dataset_dir(job_id)
    man = []
    if os.path.isdir(d):
        for n in sorted(os.listdir(d)):
            if n.lower().endswith(".wav") and not n.startswith("."):
                p = os.path.join(d, n)
                if os.path.isfile(p):
                    man.append({"name": n, "size": os.path.getsize(p)})
    write_json_atomic(os.path.join(job_dir(job_id), "dataset_manifest.json"), man)
    return man


def dataset_summary(job_id: str) -> dict:
    d = dataset_dir(job_id)
    files = []
    if os.path.isdir(d):
        for n in sorted(os.listdir(d)):
            if n.lower().endswith(".wav"):
                st = audio_stats(os.path.join(d, n))
                if "error" not in st:
                    st["name"] = n
                    files.append(st)
    total = round(sum(f["duration"] for f in files), 1)
    speech = round(sum(f["speech_s"] for f in files), 1)
    return {"files": files, "count": len(files), "duration_s": total, "speech_s": speech}


def overall_warnings(summary: dict) -> list[str]:
    out = []
    dur = summary.get("duration_s", 0)
    count = summary.get("count", 0)
    if dur < 45:
        out.append("Очень мало записей (%.0f с): нужно минимум 2–3 минуты, лучше 5–15 минут." % dur)
    elif dur < 150:
        out.append("Записей %.0f с — приемлемо для теста, для хорошего сходства лучше 5–15 минут." % dur)
    speech = summary.get("speech_s", 0)
    if dur > 0 and speech < 0.15 * dur:
        out.append("Похоже, в записях мало речи (тишина/шум). Говори ближе к микрофону.")
    if count and dur / count > 300:
        out.append("Есть очень длинные файлы (>5 мин). Обычно лучше нарезать паузы, но обучение справится.")
    return out


def create_job(voice_id: str, name: str, epochs: int, batch: int, quality: str = "custom") -> str:
    jid = new_job_id(voice_id)
    os.makedirs(dataset_dir(jid), exist_ok=True)
    write_json_atomic(os.path.join(job_dir(jid), "job.json"), {
        "job_id": jid, "voice_id": voice_id, "name": name, "epochs": int(epochs),
        "batch": int(batch), "quality": quality, "created": time.time(),
    })
    write_manifest(jid)
    return jid


def load_job(job_id: str) -> dict:
    return load_json(os.path.join(job_dir(job_id), "job.json"), {}) or {}


def list_jobs() -> list[dict]:
    out = []
    if os.path.isdir(JOBS):
        for n in sorted(os.listdir(JOBS), reverse=True):
            j = load_json(os.path.join(JOBS, n, "job.json"))
            if j:
                out.append(j)
    return out


# --------------------------------------------------------------------------- #
# runtime transport (native Windows colab-cli; no WSL)
# --------------------------------------------------------------------------- #
def _wsl(args: list[str], timeout: float = 120.0) -> tuple[int, str]:
    """Compatibility shim: legacy callers passed WSL command lines."""
    return 1, "WSL transport is disabled (native Windows colab-cli is used)"


def train_cmd(cmd: str, account: int, job_id: str, timeout: float = 300.0,
              job: dict | None = None, log=None) -> tuple[int, str]:
    """Run a training command on the account's Colab T4 via colab_runtime.

    Returns (rc, output) where output contains the marker lines the launcher
    parses: SETUP_OK/SETUP_FAIL, TRAIN_STARTED/TRAIN_FAIL, TRAIN_PROGRESS
    {json}, TRAIN_CANCELLED, UPLOAD_OK/UPLOAD_FAIL.
    """
    n = int(account or wc.active_account() or 0)
    if not n:
        return 1, "нет активного Colab-аккаунта (сначала запусти голос)"
    # bring the tunnel to this account's runtime up if needed
    if wc.tunnel_owner(wc.CLOUD_PORT) != n or not wc.tunnel_listening(wc.CLOUD_PORT):
        if not wc.ensure_tunnel(n, wc.CLOUD_PORT, SESSION, log=log):
            return 1, "нет туннеля к Colab (сначала запусти голос)"
    job = job or load_job(job_id)
    voice_id = str(job.get("voice_id") or job_id)
    voice_name = str(job.get("name") or voice_id)
    run_name = str(job.get("run_name") or re.sub(r"[^a-z0-9]+", "_", voice_name.lower()).strip("_")[:32] or "voice")
    if cmd == "setup":
        ok, lbl = wc.train_setup(n, job_id, log=log, timeout=timeout or 1800)
        return (0, "SETUP_OK") if ok else (1, "SETUP_FAIL %s" % lbl)
    if cmd == "start":
        ok, msg = wc.train_start(n, job_id, voice_id, run_name, voice_name,
                                 int(job.get("epochs") or 250), int(job.get("batch") or 8), log=log)
        return (0, "TRAIN_STARTED %s" % job_id) if ok else (1, "TRAIN_FAIL %s" % msg)
    if cmd == "status":
        prog = wc.train_status(n, job_id)
        if prog is None:
            return 1, 'TRAIN_PROGRESS {"state":"unreachable"}'
        return 0, "TRAIN_PROGRESS " + json.dumps(prog, ensure_ascii=False)
    if cmd == "cancel":
        ok, msg = wc.train_cancel(n, job_id, run_name, log=log)
        return (0, "TRAIN_CANCELLED %s" % job_id) if ok else (1, "TRAIN_CANCEL_FAIL %s" % msg)
    if cmd == "upload":
        ok, msg = wc.train_upload(n, job_id, voice_id, log=log)
        return (0, "UPLOAD_OK %s" % voice_id) if ok else (1, "UPLOAD_FAIL %s" % msg)
    return 2, "unknown command: %s" % cmd


def parse_progress(out: str) -> dict | None:
    for line in reversed(out.splitlines()):
        line = line.strip()
        i = line.find("TRAIN_PROGRESS ")
        if i >= 0:
            try:
                return json.loads(line[i + len("TRAIN_PROGRESS "):])
            except Exception:
                pass
    return None


def ping(url: str, timeout: float = 4.0) -> dict | None:
    try:
        with urllib.request.urlopen(url + "/health", timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return None


def active_account() -> int:
    try:
        return int(wc.active_account() or 0)
    except Exception:  # noqa: BLE001
        return 0


def server_for_training() -> tuple[str, int]:
    """Which running server should host training? (url, account)
    Training runs ONLY on the Colab T4 runtime (the local GTX/T600 GPU is for
    live voice only). Returns ("", account) when the Colab tunnel is down."""
    info = ping(CLOUD_URL)
    if info and info.get("ready"):
        return CLOUD_URL, active_account()
    return "", active_account()


# --------------------------------------------------------------------------- #
# voice switching
# --------------------------------------------------------------------------- #
# A voice switch must be BOUNDED and observable: the old code waited up to
# 180 s per POST /voice (x3 retries = up to 9 min) and could leave the UI on
# "Переключаю голос…" forever.  Loads measured on this PC (DirectML, 4 cores):
# girl_1 -> girl_2 ≈ 2-5 s, first load ≈ 10 s; a cold Colab T4 GPU load is
# ~3-8 s + file sync.  45 s is a generous ceiling that still surfaces a hang.
SWITCH_TIMEOUT_DEFAULT = 45.0
SWITCH_READY_WAIT_DEFAULT = 8.0
SWITCH_RETRIES_DEFAULT = 1


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    try:
        v = float(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        v = default
    if v != v:  # NaN
        v = default
    return max(lo, min(hi, v))


def switch_timeout() -> float:
    """POST /voice timeout (seconds); env RVC_SWITCH_TIMEOUT, default 45 s.

    Low bound 1 s (not 5 s) so tests / slow-network tuning can request a short
    timeout without waiting 5 s per attempt; the default stays 45 s.
    """
    return _env_float("RVC_SWITCH_TIMEOUT", SWITCH_TIMEOUT_DEFAULT, 1.0, 180.0)


def switch_ready_wait() -> float:
    """How long to wait for /health ready before POST /voice; env RVC_SWITCH_READY_WAIT."""
    return _env_float("RVC_SWITCH_READY_WAIT", SWITCH_READY_WAIT_DEFAULT, 0.0, 60.0)


def switch_retries() -> int:
    """Extra POST attempts on timeout/connection error; env RVC_SWITCH_RETRIES (default 1)."""
    return int(_env_float("RVC_SWITCH_RETRIES", SWITCH_RETRIES_DEFAULT, 0.0, 3.0))


def switch_verify_timeout() -> float:
    """How long to poll /health after POST /voice; env RVC_SWITCH_VERIFY_TIMEOUT (default 15 s)."""
    return _env_float("RVC_SWITCH_VERIFY_TIMEOUT", 15.0, 1.0, 120.0)


def _post_voice_once(server_url: str, voice_id: str, timeout: float):
    """One POST /voice -> (ok, status, detail).  Raises nothing.

    status is an HTTP code, or the string "timeout" / "connection".
    """
    url = "%s/voice?id=%s" % (server_url.rstrip("/"), urllib.parse.quote(voice_id))
    req = urllib.request.Request(url, method="POST", data=b"",
                                 headers={"Connection": "close", "Content-Length": "0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            code = r.status
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            body = ""
        detail = body[:300]
        try:
            obj = json.loads(body)
            detail = str(obj.get("error") or body)[:300]
        except Exception:  # noqa: BLE001
            pass
        return False, e.code, detail
    except Exception as e:  # noqa: BLE001
        # urllib wraps socket.timeout in URLError(reason=TimeoutError); in
        # Python 3.10+ urlopen may also raise TimeoutError directly.
        reason = getattr(e, "reason", e)
        kind = "timeout" if isinstance(reason, (TimeoutError, socket.timeout)) \
            or "timed out" in str(e).lower() else "connection"
        return False, kind, "%s: %s" % (type(e).__name__, e)
    try:
        obj = json.loads(raw)
    except Exception:  # noqa: BLE001
        return False, code, "bad JSON from /voice: %s" % raw[:200]
    if code == 200 and obj.get("ok"):
        return True, code, obj
    return False, code, str(obj.get("error") or raw[:200])


def _verify_voice(server_url: str, voice_id: str, timeout: float, log=None) -> tuple[bool, str, dict | None]:
    """Poll /health until voice_id is active and no switch is running.

    ``timeout`` bounds the poll (default: RVC_SWITCH_VERIFY_TIMEOUT, 15 s; never
    longer than the switch timeout).  Returns (ok, reason, health).  A newer
    switch to another voice means this selection was superseded (the server
    always converges to the latest want).
    """
    t0 = time.time()
    last = None
    while True:
        info = ping(server_url, timeout=min(4.0, max(1.0, timeout)))
        last = info
        if info and info.get("ready"):
            cur = str(info.get("voice") or "")
            switching = bool(info.get("switching"))
            target = str(info.get("switch_target") or "")
            if cur == voice_id and not switching:
                return True, "active", info
            if switching and target and target != voice_id:
                return False, "superseded by %s" % target, info
            if info.get("switch_error"):
                return False, "server error: %s" % info.get("switch_error"), info
        if time.time() - t0 >= timeout:
            if last is None:
                return False, "server not answering /health", None
            return False, "voice is still %r (switching=%r target=%r)" % (
                last.get("voice"), last.get("switching"), last.get("switch_target")), last
        time.sleep(0.2)


def _wait_ready(server_url: str, timeout: float, log=None) -> tuple[dict | None, float]:
    """Wait until /health reports ready.  Returns (health, waited_seconds)."""
    t0 = time.time()
    info = None
    while True:
        info = ping(server_url, timeout=min(3.0, max(1.0, timeout)))
        if info and info.get("ready"):
            return info, time.time() - t0
        if time.time() - t0 >= timeout:
            return info, time.time() - t0
        time.sleep(0.25)


def _cloud_sync_voice(voice_id: str, account: int, log=None) -> tuple[bool, str]:
    """Bounded pull of the voice files from the PC file server to the Colab VM.

    Mirrors colab_runtime.switch_voice's sync step, but with a bounded
    vm_exec timeout and stage logging; the POST /voice is done separately by
    sync_and_switch_voice with a bounded HTTP timeout.
    """
    def say(m):
        if log:
            log(m)

    voice_files = tuple(getattr(wc, "VOICE_FILES", ()) or
                        ("voice.onnx", "index.npy", "rvc.json", "meta.json", "reference.wav"))
    voices_dir = getattr(wc, "VOICES_DIR", os.path.join(HERE, "voices"))
    http_port = int(getattr(wc, "HTTP_PORT", 19000))
    vdir = os.path.join(voices_dir, voice_id)
    files = {}
    for fn in voice_files:
        p = os.path.join(vdir, fn)
        if os.path.isfile(p):
            files[fn] = os.path.getsize(p)
    if "voice.onnx" not in files or "index.npy" not in files:
        return False, "voice %r is not installed locally (%s)" % (voice_id, vdir)
    n = int(account or wc.active_account() or 0)
    if not n:
        return False, "no active Colab account"
    timeout = _env_float("RVC_CLOUD_SYNC_TIMEOUT", 240.0, 30.0, 600.0)
    script = (
        "import json, os, urllib.parse, urllib.request\n"
        "vid = %s\n"
        "files = %s\n"
        "d = '/content/voices/' + vid\n"
        "os.makedirs(d, exist_ok=True)\n"
        "base = 'http://127.0.0.1:%d/voice/voices/' + urllib.parse.quote(vid) + '/'\n"
        "for fn, want in files.items():\n"
        "    dst = os.path.join(d, fn)\n"
        "    if os.path.isfile(dst) and os.path.getsize(dst) == want:\n"
        "        print('SKIP', fn); continue\n"
        "    tmp = dst + '.part'\n"
        "    with urllib.request.urlopen(base + fn, timeout=120) as r, open(tmp, 'wb') as f:\n"
        "        while True:\n"
        "            b = r.read(1 << 20)\n"
        "            if not b: break\n"
        "            f.write(b)\n"
        "    if os.path.getsize(tmp) != want:\n"
        "        raise SystemExit('size mismatch for ' + fn)\n"
        "    os.replace(tmp, dst)\n"
        "    print('GOT', fn, want)\n"
        "print('SYNCED', vid)\n" % (json.dumps(voice_id), json.dumps(files), http_port)
    )
    t0 = time.time()
    out = wc.vm_exec(n, script, timeout=timeout, retries=1)
    dt = time.time() - t0
    if "SYNCED" in (out or ""):
        say("[switch] cloud sync ok in %.1fs" % dt)
        return True, "synced in %.1fs" % dt
    return False, "cloud sync failed after %.1fs: %s" % (dt, (out or "").strip()[-200:])


def sync_and_switch_voice(voice_id: str, server_url: str, account: int, log=None) -> bool:
    """Make the running server use voice_id (sync files to Colab first when cloud).

    Robust and bounded:
      * /health is checked first: if the server already serves voice_id, return
        immediately (no reload, no file sync — important for a live voice).
      * if the server is still loading another voice, wait for /health ready.
      * LOCAL: POST /voice with a bounded timeout (RVC_SWITCH_TIMEOUT, default
        45 s), one retry on timeout/connection error, then verify via /health.
      * CLOUD: sync voice files with a bounded vm_exec, then the same bounded
        POST + verify.  (colab_runtime.switch_voice still has a 180 s POST for
        the bringup path; this helper does not call it.)
      * every stage logs its duration; a failure reports the exact stage.
    No locks are held while sleeping/polling.
    """
    def say(m):
        if log:
            log(m)

    voice_id = (voice_id or "").strip()
    if not voice_id:
        say("[switch] empty voice id")
        return False
    server_url = (server_url or "").rstrip("/")
    t_all = time.time()
    timeout = switch_timeout()
    say("[switch] target=%s server=%s timeout=%.0fs" % (voice_id, server_url, timeout))

    t0 = time.time()
    v_timeout = switch_verify_timeout()
    info = ping(server_url, timeout=max(1.0, min(4.0, timeout)))
    if info and info.get("ready") and info.get("voice") == voice_id and not info.get("switching"):
        say("[switch] server already on %r (%.2fs)" % (voice_id, time.time() - t_all))
        return True
    if info and info.get("ready") and info.get("switching") and info.get("switch_target") == voice_id:
        say("[switch] server is already loading %r — waiting for it…" % voice_id)
        ok, why, health = _verify_voice(server_url, voice_id, v_timeout, log=say)
        if ok:
            say("[switch] done (waited for in-flight load): %r in %.2fs" % (voice_id, time.time() - t_all))
        else:
            say("[switch] FAILED waiting for in-flight load: %s" % why)
        return ok

    t0 = time.time()
    info, waited = _wait_ready(server_url, switch_ready_wait(), log=say)
    say("[switch] stage=ready wait=%.2fs ready=%s" % (waited, bool(info and info.get("ready"))))
    if not (info and info.get("ready")):
        say("[switch] FAILED stage=not-ready: server %s is not ready (%s)" %
            (server_url, "no /health" if info is None else "ready=false"))
        return False
    if info.get("voice") == voice_id and not info.get("switching"):
        say("[switch] server already on %r fast (%.2fs)" % (voice_id, time.time() - t_all))
        return True

    # 2) cloud: sync files first (bounded)
    if server_url.startswith(CLOUD_URL):
        t0 = time.time()
        say("[switch] stage=cloud-sync voice=%s" % voice_id)
        ok, why = _cloud_sync_voice(voice_id, account, log=say)
        say("[switch] stage=cloud-sync %.2fs ok=%s %s" % (time.time() - t0, ok, "" if ok else why))
        if not ok:
            say("[switch] FAILED stage=cloud-sync: %s" % why)
            return False

    # 3) POST /voice (bounded, retry once on timeout/connection error)
    attempts = 1 + switch_retries()
    why_final = ""
    for attempt in range(1, attempts + 1):
        t0 = time.time()
        ok, status, detail = _post_voice_once(server_url, voice_id, timeout)
        dt = time.time() - t0
        if ok:
            sw = detail.get("switch_sec") if isinstance(detail, dict) else None
            say("[switch] stage=post attempt=%d/%d %.2fs ok voice=%s switch_sec=%s" %
                (attempt, attempts, dt, voice_id, sw))
            break
        why_final = "status=%s %s" % (status, detail)
        say("[switch] stage=post attempt=%d/%d %.2fs FAILED %s" % (attempt, attempts, dt, why_final))
        # 4xx (unknown voice / bad request / disabled multi-voice): do not retry
        if isinstance(status, int) and 400 <= status < 500:
            say("[switch] FAILED stage=post: %s (not retryable)" % why_final)
            return False
        if attempt < attempts:
            pause = 0.5
            say("[switch] retrying POST /voice in %.1fs…" % pause)
            time.sleep(pause)
    else:
        say("[switch] FAILED stage=post: %s after %d attempt(s)" % (why_final, attempts))
        return False

    # 4) verify through /health (polls while the queue drains).  The verify
    #    window is bounded by RVC_SWITCH_VERIFY_TIMEOUT (default 15 s) and never
    #    longer than the switch timeout.
    ok, why, health = _verify_voice(server_url, voice_id,
                                    min(v_timeout, max(1.0, timeout)), log=say)
    total = time.time() - t_all
    if ok:
        say("[switch] OK voice=%s total=%.2fs (health: switching=%s)" %
            (voice_id, total, bool(health and health.get("switching"))))
        return True
    say("[switch] FAILED stage=verify after %.2fs: %s" % (total, why))
    return False


# --------------------------------------------------------------------------- #
# training session (background worker used by the launcher dialog)
# --------------------------------------------------------------------------- #
# --- lost-T4 detection & auto-recovery (pure decision logic, unit tested) ---- #
# Colab T4 runtimes are killed after ~10-30 min idle or when the Colab time
# runs out.  When the T4/session disappears, a new T4 is brought up on another
# account and the SAME job is started again: train_runner pulls the latest
# checkpoint set from the PC (voice/train_jobs/<job>/ckpt/) and standard_train.py
# continues from that epoch.
RECOVER_LOST_S = 75.0             # consecutive seconds without a usable status before recovering
RECOVER_MAX_ATTEMPTS = 4          # bounded reconnect attempts
RECOVER_BACKOFF_S = (5, 15, 30, 60)  # exponential-ish backoff before each attempt
RECOVER_POLL_S = 5.0              # sleep between status polls while lost (below threshold)

# Text fragments in a failed status poll / colab output that mean "the T4 or its
# session is gone" (as opposed to a real answer from a live job).
LOST_MARKERS = (
    "session 'rvc' not found", "session not found", "no such session", "not found",
    "unreachable", "нет туннеля", "timed out", "timeout", "network is unreachable",
    "connectionerror", "connection was lost", "connection reset", "connection aborted",
    "websocket connection failed", "max retries exceeded", "failed to establish a new connection",
    "remote end closed", "broken pipe", "spawn failed", "ssh: connect", "connection refused",
)


def looks_lost(out: str) -> bool:
    """True when a command's output says the T4/session/transport is gone.

    Used for setup/start failures: only such failures are worth reconnecting
    for; a real job error (e.g. the trainer exited at once) must be reported as
    a failure, not retried on other accounts.
    """
    text = (out or "").lower()
    return any(tok in text for tok in LOST_MARKERS)


def classify_status_result(rc: int, out: str, prog: dict | None) -> str:
    """Classify one status poll: 'ok' (a real job state), 'lost' (T4/session unreachable) or 'empty'.

    'lost' is not final by itself: the polling loop waits RECOVER_LOST_S before
    deciding to reconnect (see train_recover_decide), so a couple of network
    hiccups never trigger a reconnect.
    """
    if isinstance(prog, dict):
        st = str(prog.get("state") or "").strip().lower()
        if st in ("unreachable", "missing"):
            return "lost"
        if st:
            return "ok"
    text = (out or "").lower()
    if any(tok in text for tok in LOST_MARKERS):
        return "lost"
    if not (out or "").strip():
        return "empty"
    if rc != 0:
        return "lost"
    return "empty"


def train_recover_decide(fails: int = 0, attempts: int = 0, cancelled: bool = False,
                         lost_seconds: float = 0.0, hard_failure: bool = False,
                         threshold_s: float = RECOVER_LOST_S,
                         max_attempts: int = RECOVER_MAX_ATTEMPTS,
                         backoff_s: tuple = RECOVER_BACKOFF_S) -> dict:
    """Pure decision helper: what to do after a lost/unusable T4 status poll.

    Inputs:
      fails        consecutive unusable status polls (for logging/tests)
      attempts     reconnect attempts already used (0 = none yet)
      cancelled    user pressed Stop (or cancel_event is set) -> never reconnect
      lost_seconds time since the last usable status poll
      hard_failure an explicit failure (engine setup / job start failed) that
                   counts as lost immediately, without waiting `threshold_s`
      threshold_s  how long the T4 may stay unreachable before reconnecting
      max_attempts bound on reconnect attempts
      backoff_s    delays before attempts 1..N (last value repeats)

    Returns one of:
      {"action": "wait", ...}        keep polling (not lost long enough / no failure)
      {"action": "recover", "attempt": k, "sleep": s,
       "message": "T4 потеряна — переподключаюсь на другой аккаунт…", "reason": ...}
      {"action": "fail", "attempts": n, "error": "...", "sleep": 0, "reason": ...}
      {"action": "cancelled", "sleep": 0, "reason": "cancelled"}
    """
    if cancelled:
        return {"action": "cancelled", "attempts": int(attempts), "sleep": 0.0, "reason": "cancelled"}
    lost = bool(hard_failure) or (float(lost_seconds or 0.0) >= float(threshold_s))
    if not lost:
        return {"action": "wait", "attempts": int(attempts), "sleep": 0.0,
                "reason": "hard" if not fails else "transient"}
    if int(attempts) >= int(max_attempts):
        return {"action": "fail", "attempts": int(attempts), "sleep": 0.0,
                "error": "T4 потеряна, не удалось переподключиться за %d попыток" % int(attempts),
                "reason": "exhausted"}
    idx = min(int(attempts), max(0, len(backoff_s) - 1))
    delay = float(backoff_s[idx]) if backoff_s else 0.0
    return {"action": "recover", "attempt": int(attempts) + 1, "attempts": int(attempts), "sleep": delay,
            "message": "T4 потеряна — переподключаюсь на другой аккаунт…",
            "reason": "hard" if hard_failure else "lost_%.0fs" % float(lost_seconds or 0.0)}


@dataclass
class TrainSession:
    job_id: str = ""
    voice_id: str = ""
    name: str = ""
    epochs: int = 0
    batch: int = 16
    state: str = "idle"
    step: int = 0
    steps: int = 5
    label: str = ""
    epoch: int = 0
    eta_s: int | None = None
    error: str = ""
    log: list = field(default_factory=list)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    _thread: threading.Thread | None = None

    def say(self, msg: str):
        self.log.append(msg)

    def cancel(self):
        self.cancel_event.set()
        if self.job_id:
            threading.Thread(target=self._cancel_remote, daemon=True).start()

    def _cancel_remote(self):
        try:
            rc, out = train_cmd("cancel", self.account, self.job_id, timeout=120, log=self.say)
            self.say("Отмена: " + (out.strip().splitlines()[-1] if out.strip() else "отправлено"))
        except Exception as e:  # noqa: BLE001
            self.say("Отмена: %r" % (e,))

    # accumulators filled by the launcher before start()
    account: int = 0
    server_url: str = ""
    make_default: bool = True
    on_change: object = None
    on_done: object = None

    def start(self):
        self.state = "starting"
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _notify(self):
        if callable(self.on_change):
            try:
                self.on_change(self)
            except Exception:
                pass

    def _run(self):
        try:
            self._run_inner()
        except Exception as e:  # noqa: BLE001
            self.state = "failed"
            self.error = repr(e)
            self.say("Ошибка: %r" % (e,))
        self._notify()

    def _lost(self, out: str = "") -> str:
        """One-line reason why the T4/session looks gone (for the log)."""
        text = (out or "").strip().replace("\n", " ")
        if text:
            return text[-240:]
        return "status: unreachable"

    def _finish_failed(self, error: str):
        self.state = "failed"
        self.error = error
        self.label = "Ошибка"
        self.say("Ошибка обучения: " + error[:400])
        self._notify()

    def _recover(self, *, attempts: int, dead_account: int, phase: str, reason: str = "",
                 hard_failure: bool = False) -> tuple[bool, int, int, str]:
        """Bring the job back on a NEW T4 after the previous VM/session was lost.

        Bounded by RECOVER_MAX_ATTEMPTS; never runs after cancel_event is set.
        Returns (ok, account, attempts_used, error).  On success self.account is
        updated and training continues from the PC checkpoint (train_runner pulls
        it before starting standard_train.py).
        """
        while True:
            if self.cancel_event.is_set():
                self._finish_cancelled()
                return False, int(self.account or 0), attempts, "cancelled"
            dec = train_recover_decide(fails=1, attempts=attempts, cancelled=False,
                                       lost_seconds=1e9, hard_failure=hard_failure)
            if dec["action"] == "fail":
                error = str(dec.get("error") or "T4 потеряна, переподключение не удалось")
                if reason:
                    error += " (%s)" % reason[:180]
                return False, int(self.account or 0), attempts, error
            attempts = int(dec.get("attempts") or attempts) + 1
            attempt_no = int(dec.get("attempt") or attempts)
            delay = float(dec.get("sleep") or 0.0)
            self.say("%s (попытка %d/%d)" % (dec.get("message") or "T4 потеряна — переподключаюсь на другой аккаунт…",
                                             attempt_no, RECOVER_MAX_ATTEMPTS))
            if reason:
                self.say("Причина: " + reason[:240])
            self.state = "reconnecting" if phase != "setup" else "setup"
            self.label = "T4 потеряна — переподключаюсь на другой аккаунт… (попытка %d/%d)" % (
                attempt_no, RECOVER_MAX_ATTEMPTS)
            self._notify()
            # backoff in short slices so a Stop press is honoured immediately
            t0 = time.time()
            while delay > 0 and time.time() - t0 < delay:
                if self.cancel_event.is_set():
                    self._finish_cancelled()
                    return False, int(self.account or 0), attempts, "cancelled"
                time.sleep(min(1.0, max(0.05, delay - (time.time() - t0))))
            # mark the dead account as failed (cooled down) so the next bring-up
            # prefers a different account
            old = int(self.account or 0)
            try:
                if old:
                    wc.mark_failed(old, 180)
            except Exception as e:  # noqa: BLE001
                self.say("(не удалось пометить аккаунт %d: %r)" % (old, e))
            self.say("Поднимаю новую T4 на другом аккаунте…")
            self.label = "Поднимаю новую T4 на другом аккаунте…"
            self._notify()
            try:
                res = wc.bringup(0, voice_id="", log=self.say, exclude=old,
                                 should_stop=self.cancel_event.is_set)
            except Exception as e:  # noqa: BLE001
                res = {"ok": False, "error": repr(e), "account": 0}
            if self.cancel_event.is_set():
                self._finish_cancelled()
                return False, old, attempts, "cancelled"
            if not res.get("ok"):
                reason = str(res.get("error") or "bringup failed")
                self.say("Не удалось поднять T4: " + reason[:240])
                continue
            new_acc = int(res.get("account") or 0)
            self.account = new_acc
            self.say("Новая T4 готова (аккаунт %d). Проверяю движок обучения…" % new_acc)
            # A fresh VM has no engine: setup is idempotent and installs it again
            # (5-10 min); when bringup cleaned the runtime, setup reinstalls.
            self.state = "setup"
            self.label = "Готовлю движок обучения на новой T4…"
            self._notify()
            rc, out = train_cmd("setup", new_acc, self.job_id, timeout=1500, log=self.say)
            if "SETUP_OK" not in out and rc != 0:
                last = (out.strip().splitlines()[-1][:240] if out.strip() else "нет вывода")
                self.say("Движок не подготовлен на новой T4: " + last)
                reason = last
                try:
                    wc.mark_failed(new_acc, 180)
                except Exception:  # noqa: BLE001
                    pass
                continue
            self.say("Движок готов. Продолжаю обучение с последнего чекпоинта…")
            self.state = "starting"
            self.label = "Запускаю обучение (продолжаю с последнего чекпоинта)…"
            self._notify()
            rc, out = train_cmd("start", new_acc, self.job_id, timeout=300, log=self.say)
            for ln in out.splitlines():
                if ln.startswith("TRAIN_") or "Traceback" in ln:
                    self.say(ln[:300])
            if "TRAIN_STARTED" not in out:
                last = (out.strip().splitlines()[-1][:240] if out.strip() else "нет вывода")
                self.say("Не удалось запустить обучение на новой T4: " + last)
                reason = last
                try:
                    wc.mark_failed(new_acc, 180)
                except Exception:  # noqa: BLE001
                    pass
                continue
            self.state = "running"
            self.label = "Обучение продолжается с последнего чекпоинта…"
            self._notify()
            self.say("Обучение продолжается на аккаунте %d с последнего чекпоинта." % new_acc)
            return True, new_acc, attempts, ""

    def _run_inner(self):
        jid = self.job_id
        self.say("Данные: %s | имя голоса: %s | эпох: %d" % (jid, self.name, self.epochs))
        # 1. engine setup on the T4 (idempotent, cached for the runtime); a lost
        # T4 during setup is recovered the same way as during training.
        attempts = 0
        self.state = "setup"
        self.label = "Готовлю движок обучения на T4 (один раз за сессию, 5–10 мин)…"
        self._notify()
        rc, out = train_cmd("setup", self.account, jid, timeout=1500, log=self.say)
        for ln in out.splitlines():
            if ln.startswith("SETUP") or "Traceback" in ln or "error" in ln.lower():
                self.say(ln[:300])
        if "SETUP_OK" not in out and rc != 0:
            if looks_lost(out):
                ok, _acc, attempts, err = self._recover(attempts=attempts, dead_account=int(self.account or 0),
                                                        phase="setup", reason=self._lost(out), hard_failure=True)
                if not ok:
                    if self.cancel_event.is_set():
                        return
                    self._finish_failed("Не удалось подготовить движок обучения: " + err[:300])
                    return
            else:
                self._finish_failed("Не удалось подготовить движок обучения: " +
                                    (out.strip().splitlines()[-1][:300] if out.strip() else "нет вывода"))
                return
        self.say("Движок обучения готов.")
        if self.cancel_event.is_set():
            self._finish_cancelled()
            return

        # 2. start training
        self.state = "starting"
        self.label = "Запускаю обучение…"
        self._notify()
        rc, out = train_cmd("start", self.account, jid, timeout=300, log=self.say)
        for ln in out.splitlines():
            if ln.startswith("TRAIN_") or "Traceback" in ln:
                self.say(ln[:300])
        if "TRAIN_STARTED" not in out:
            if looks_lost(out):
                ok, _acc, attempts, err = self._recover(attempts=attempts, dead_account=int(self.account or 0),
                                                        phase="start", reason=self._lost(out), hard_failure=True)
                if not ok:
                    if self.cancel_event.is_set():
                        return
                    self._finish_failed("Не удалось запустить обучение: " + err[:300])
                    return
            else:
                self._finish_failed("Не удалось запустить обучение: " +
                                    (out.strip().splitlines()[-1][:300] if out.strip() else "нет вывода"))
                return

        # 3. poll progress; if the T4/session disappears for RECOVER_LOST_S
        # seconds (or the runtime reports it missing), reconnect on another
        # account and continue the SAME job from the last PC checkpoint.
        self.state = "running"
        self.label = "Обучение…"
        self._notify()
        started = time.time()
        last_state = ""
        last_ok = time.time()
        fails = 0
        while True:
            if self.cancel_event.is_set():
                self._finish_cancelled()
                return
            rc, out = train_cmd("status", self.account, jid, timeout=120)
            prog = parse_progress(out)
            kind = classify_status_result(rc, out, prog)
            if kind != "ok":
                fails += 1
                lost_for = time.time() - last_ok
                dec = train_recover_decide(fails=fails, attempts=attempts, cancelled=self.cancel_event.is_set(),
                                           lost_seconds=lost_for)
                if dec["action"] == "wait":
                    # a short network hiccup: keep polling (log once)
                    if fails == 1:
                        self.say("Связь с T4 нестабильна — жду…")
                    if time.time() - started > 3600 * 8:
                        break
                    self._notify()
                    time.sleep(RECOVER_POLL_S)
                    continue
                if dec["action"] == "cancelled":
                    self._finish_cancelled()
                    return
                ok, _acc, attempts, err = self._recover(
                    attempts=attempts, dead_account=int(self.account or 0),
                    phase="poll", reason=self._lost(out),
                    hard_failure=(dec.get("reason") == "hard"))
                if not ok:
                    if self.cancel_event.is_set():
                        return
                    self._finish_failed("T4 потеряна: " + err[:300])
                    return
                last_ok = time.time()
                fails = 0
                last_state = ""
                continue
            # a real answer from a live job
            fails = 0
            last_ok = time.time()
            st = prog.get("state", "")
            if st != last_state:
                self.say("Состояние: %s %s" % (st, prog.get("label", "")))
                last_state = st
            self.step = int(prog.get("step", 0) or 0)
            self.steps = int(prog.get("steps", 5) or 5)
            self.epoch = int(prog.get("epoch", 0) or 0)
            self.label = str(prog.get("label") or "")
            self.eta_s = prog.get("eta_s")
            if prog.get("batch_used"):
                self.batch = int(prog["batch_used"])
            tail = prog.get("log_tail") or []
            for ln in tail[-3:]:
                if ln and ln not in self.log and not ln.startswith("@@"):
                    self.log.append(ln[:240])
            self._notify()
            if st == "done":
                break
            if st in ("failed", "cancelled", "done_upload_failed"):
                if st == "failed":
                    self.state = "failed"
                    self.error = str(prog.get("error") or "обучение завершилось с ошибкой")
                    self.say("Ошибка обучения: " + self.error[:400])
                    self._notify()
                    return
                elif st == "cancelled":
                    self._finish_cancelled()
                    return
                elif st == "done_upload_failed":
                    # training finished, zip upload failed -> retry via upload command
                    self.say("Голос обучен, но не загрузился — повторяю загрузку…")
                    urc, uout = train_cmd("upload", self.account, jid, timeout=600, log=self.say)
                    self.say("Загрузка: " + (uout.strip().splitlines()[-1] if uout.strip() else "?"))
                    if "UPLOAD_OK" not in uout:
                        self.state = "failed"
                        self.error = "Голос обучен, но файл не удалось скачать с Colab. Можно повторить загрузку позже."
                        self._notify()
                        return
                break
            time.sleep(5)

        # 4. import the trained voice
        self.state = "importing"
        self.label = "Устанавливаю голос…"
        self._notify()
        zip_path = os.path.join(INCOMING, self.voice_id + ".zip")
        if not os.path.isfile(zip_path):
            # allow a slightly different name (sanitized)
            cands = []
            if os.path.isdir(INCOMING):
                for n in os.listdir(INCOMING):
                    if n.endswith(".zip") and self.voice_id in n and os.path.getmtime(os.path.join(INCOMING, n)) > started - 60:
                        cands.append(os.path.join(INCOMING, n))
            if cands:
                zip_path = max(cands, key=os.path.getmtime)
        if not os.path.isfile(zip_path):
            self.state = "failed"
            self.error = "Обучение завершено, но архив голоса не найден в %s" % INCOMING
            self._notify()
            return
        try:
            sys.path.insert(0, HERE)
            import voices  # noqa: PLC0415
            res = voices.import_voice(zip_path, name=self.name, voice_id=self.voice_id, make_default=self.make_default)
            self.voice_id = res["id"]
            self.name = res["name"]
            self.say("Голос установлен: %s (%s)" % (res["name"], res["id"]))
        except Exception as e:  # noqa: BLE001
            self.state = "failed"
            self.error = "Не удалось установить голос: %r" % (e,)
            self._notify()
            return
        # checkpoints of a finished job are no longer needed for resume
        try:
            ck = os.path.join(job_dir(self.job_id), "ckpt")
            if os.path.isdir(ck):
                shutil.rmtree(ck, ignore_errors=True)
                self.say("Чекпоинты обучения удалены (голос установлен).")
        except Exception:  # noqa: BLE001
            pass

        # 5. switch the running server to the new voice (if any)
        if self.server_url and self.server_url == CLOUD_URL:
            self.state = "switching"
            self.label = "Переключаю сервер на новый голос…"
            self._notify()
            ok = sync_and_switch_voice(self.voice_id, self.server_url, self.account, log=self.say)
            if not ok:
                self.say("Голос добавлен, но сервер не переключился — выбери его в списке голосов вручную.")
        elif self.server_url == LOCAL_URL:
            ok = sync_and_switch_voice(self.voice_id, self.server_url, self.account, log=self.say)
            if not ok:
                self.say("Голос добавлен, но локальный сервер не переключился — выбери его вручную.")

        self.state = "done"
        self.label = "Готово"
        self._notify()
        if callable(self.on_done):
            try:
                self.on_done(self)
            except Exception:
                pass

    def _finish_cancelled(self):
        self.state = "cancelled"
        self.label = "Отменено"
        self.say("Обучение отменено.")
        self._notify()


# --------------------------------------------------------------------------- #
# CLI (for testing without the GUI)
# --------------------------------------------------------------------------- #
def _main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="RVC voice training manager (PC side)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("list", help="list voices")
    p = sub.add_parser("import", help="import a voice folder/zip")
    p.add_argument("source")
    p.add_argument("--name")
    p.add_argument("--default", action="store_true")
    p = sub.add_parser("export", help="export a voice to zip")
    p.add_argument("voice_id")
    p.add_argument("--out")
    p = sub.add_parser("scan", help="list voices in the standard app folder (optional import source)")
    p = sub.add_parser("train", help="train a voice from audio files")
    p.add_argument("--name", required=True)
    p.add_argument("--voice-id", default="")
    p.add_argument("--files", nargs="+", required=True)
    p.add_argument("--epochs", type=int, default=0)
    p.add_argument("--quality", default="good", choices=list(QUALITY))
    p.add_argument("--batch", type=int, default=16)
    p.add_argument("--account", type=int, default=0)
    p.add_argument("--no-default", action="store_true")
    p.add_argument("--json", action="store_true", help="machine-readable progress lines")
    a = ap.parse_args(argv)

    sys.path.insert(0, HERE)
    import voices  # noqa: PLC0415
    voices.migrate_single_voice()

    if a.cmd == "list":
        print(json.dumps({"default": voices.default_voice(), "voices": voices.list_voices()}, ensure_ascii=False, indent=2))
        return 0
    if a.cmd == "scan":
        fn = getattr(voices, "scan_standard", None) or getattr(voices, "scan_mimicore", None)  # legacy alias
        print(json.dumps(fn() if fn else [], ensure_ascii=False, indent=2))
        return 0
    if a.cmd == "import":
        print(json.dumps(voices.import_voice(a.source, name=a.name, make_default=a.default), ensure_ascii=False))
        return 0
    if a.cmd == "export":
        print(voices.export_voice(a.voice_id, a.out))
        return 0
    if a.cmd == "train":
        epochs = a.epochs or QUALITY[a.quality]["epochs"]
        vid = (a.voice_id or "").strip() or voices.unique_id(voices.slugify(a.name))
        jid = create_job(vid, a.name, epochs, a.batch, a.quality)
        print("JOB", jid, "voice_id", vid, "epochs", epochs, flush=True)
        summary = {"count": 0, "duration_s": 0.0, "speech_s": 0.0, "files": []}
        for f in a.files:
            st = add_audio_file(jid, f)
            print("  + %s -> %s (%.1f s)" % (os.path.basename(f), st.get("name"), st.get("duration", 0)), flush=True)
            summary["files"].append(st)
            summary["count"] += 1
            summary["duration_s"] += st.get("duration", 0)
            summary["speech_s"] += st.get("speech_s", 0)
        for w in overall_warnings(summary):
            print("  ! " + w, flush=True)
        url, acc = server_for_training()
        if not url:
            print("Сервер не запущен (ни Colab, ни локальный). Сначала запусти голос.", file=sys.stderr)
            return 2
        account = a.account or acc
        print("Сервер:", url, "аккаунт:", account, flush=True)
        sess = TrainSession(job_id=jid, voice_id=vid, name=a.name, epochs=epochs, batch=a.batch,
                            account=account, server_url=url, make_default=not a.no_default)
        printed = [0]

        def on_change(s: TrainSession):
            while printed[0] < len(s.log):
                line = s.log[printed[0]]
                printed[0] += 1
                print(line, flush=True)
            if a.json:
                print("PROGRESS " + json.dumps({"state": s.state, "step": s.step, "steps": s.steps,
                                                "epoch": s.epoch, "epochs": s.epochs, "batch": s.batch,
                                                "eta_s": s.eta_s, "label": s.label, "error": s.error},
                                               ensure_ascii=False), flush=True)

        sess.on_change = on_change
        sess.start()
        sess._thread.join()
        on_change(sess)
        print("RESULT", json.dumps({"state": sess.state, "voice_id": sess.voice_id, "name": sess.name,
                                    "error": sess.error}, ensure_ascii=False), flush=True)
        return 0 if sess.state == "done" else 1
    return 2


if __name__ == "__main__":
    sys.exit(_main())
