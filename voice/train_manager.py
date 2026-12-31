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
import subprocess
import sys
import threading
import time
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
def sync_and_switch_voice(voice_id: str, server_url: str, account: int, log=None) -> bool:
    """Make the running server use voice_id (sync files to Colab first when cloud)."""
    def say(m):
        if log:
            log(m)

    # Already serving it? Nothing to do (and never resync an active voice).
    info = ping(server_url)
    if info and info.get("voice") == voice_id:
        say("Сервер уже на голосе «%s»." % voice_id)
        return True
    if server_url.startswith(CLOUD_URL):
        say("Синхронизирую голос на Colab: %s …" % voice_id)
        n = int(account or wc.active_account() or 0)
        if not n or not wc.switch_voice(n, voice_id, log=say):
            say("Не удалось синхронизировать/переключить голос на Colab.")
            return False
        info = ping(server_url)
        ok = bool(info and info.get("voice") == voice_id)
        say("Активный голос на сервере: %s" % (info.get("voice") if info else "?"))
        return ok
    url = "%s/voice?id=%s" % (server_url, urllib.parse.quote(voice_id))
    for attempt in range(1, 4):
        try:
            req = urllib.request.Request(url, method="POST", data=b"")
            with urllib.request.urlopen(req, timeout=180) as r:
                resp = json.loads(r.read().decode("utf-8", "replace"))
            break
        except Exception as e:  # noqa: BLE001
            body = ""
            try:
                body = e.read().decode("utf-8", "replace")  # type: ignore[attr-defined]
            except Exception:
                pass
            if attempt == 3:
                say("Сервер не переключил голос: %s %s" % (e, body[:200]))
                return False
            time.sleep(2)
    info = ping(server_url)
    ok = bool(info and info.get("voice") == voice_id)
    say("Активный голос на сервере: %s" % (info.get("voice") if info else "?"))
    return ok


# --------------------------------------------------------------------------- #
# training session (background worker used by the launcher dialog)
# --------------------------------------------------------------------------- #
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

    def _run_inner(self):
        jid = self.job_id
        self.say("Данные: %s | имя голоса: %s | эпох: %d" % (jid, self.name, self.epochs))
        # 1. engine setup on the T4 (idempotent, cached for the runtime)
        self.state = "setup"
        self.label = "Готовлю движок обучения на T4 (один раз за сессию, 5–10 мин)…"
        self._notify()
        rc, out = train_cmd("setup", self.account, jid, timeout=1500, log=self.say)
        for ln in out.splitlines():
            if ln.startswith("SETUP") or "Traceback" in ln or "error" in ln.lower():
                self.say(ln[:300])
        if "SETUP_OK" not in out and rc != 0:
            self.state = "failed"
            self.error = "Не удалось подготовить движок обучения: " + (out.strip().splitlines()[-1][:300] if out.strip() else "нет вывода")
            self._notify()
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
            self.state = "failed"
            self.error = "Не удалось запустить обучение: " + (out.strip().splitlines()[-1][:300] if out.strip() else "нет вывода")
            self._notify()
            return

        # 3. poll progress
        self.state = "running"
        self.label = "Обучение…"
        self._notify()
        started = time.time()
        last_state = ""
        while True:
            if self.cancel_event.is_set():
                self._finish_cancelled()
                return
            rc, out = train_cmd("status", self.account, jid, timeout=120)
            prog = parse_progress(out)
            if not prog:
                # transient WSL/colab hiccup: keep waiting for a while
                if time.time() - started > 3600 * 8:
                    break
                time.sleep(4)
                continue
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
    p = sub.add_parser("scan", help="list voices in the Mimicore app folder (optional import source)")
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
        print(json.dumps(voices.scan_mimicore(), ensure_ascii=False, indent=2))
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
