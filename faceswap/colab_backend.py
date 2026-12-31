# -*- coding: utf-8 -*-
"""Face swap on a Colab T4 GPU via VirtualLive's native colab-cli stack.

Why: a T4 is ~10x faster than a local GPU for inswapper + GFPGAN. This module
reuses the already working setup from ``voice/colab_runtime.py`` +
``voice/pycolab/Scripts/colab.exe``, but uses a **separate session** (default
``faceswap``) and does **not** touch the RVC session or its tunnel ports
(8788/8765/19000/19002). Only ``colab exec/upload/download`` are used, over
colab-cli's own WebSocket channel.

The shared-T4 backend (``shared_backend.py``) is the default in the UI; this
legacy separate-session backend remains available as a fallback and still works
if someone explicitly chooses it.

Public API
----------
``ColabT4Backend``:
    * ``status()`` -> dict (available, reason, account, session, gpu)
    * ``ensure_ready()`` -> (ok, reason)  (finds/creates a T4 session)
    * ``swap_photo(src, dst, out, which, enhancer, progress_cb, cancel_event)``
    * ``swap_video(src, dst, out, which, enhancer, detect_every, progress_cb, cancel_event)``
    * ``stop()`` (optional, stops the faceswap session to free the T4)
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from typing import Callable, Dict, List, Optional, Sequence, Tuple

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WS_ROOT = os.path.dirname(BASE_DIR)
# Voice module directory: <root>/voice (was rvc-cloud in the legacy layout).
RVC_CLOUD = os.environ.get("VL_VOICE_DIR") or os.path.join(WS_ROOT, "voice")

# voice/colab_runtime.py is the canonical implementation we reuse.
if RVC_CLOUD not in sys.path:
    sys.path.insert(0, RVC_CLOUD)


def _import_runtime():
    """Import colab_runtime (VirtualLive) with a fallback to legacy wincolab."""
    try:
        import colab_runtime
        return colab_runtime
    except Exception:
        import wincolab  # type: ignore[import-not-found]
        return wincolab


SESSION = os.environ.get("FACESWAP_COLAB_SESSION", "faceswap")
MODELS_DIR = (
    (os.environ.get("VL_FS_MODELS") or "").strip()
    or (os.environ.get("FS_MODELS") or "").strip()
    or os.path.join(BASE_DIR, "models")
)
REMOTE_ROOT = "/content/faceswap"
REMOTE_MODELS = REMOTE_ROOT + "/models"
REMOTE_WORK = REMOTE_ROOT + "/work"
REMOTE_OUT = REMOTE_ROOT + "/out"

# Locally required model files (already in faceswap/models) and their HF fallbacks
# (used only if the reverse tunnel to the PC is unavailable).
MODEL_FILES = {
    "inswapper_128.onnx": 554253681,
    "gfpgan-1024.onnx": 365875079,
}
HF_MODELS = {
    "inswapper_128.onnx": "https://huggingface.co/hacksider/deep-live-cam/resolve/main/inswapper_128.onnx",
    "gfpgan-1024.onnx": "https://huggingface.co/hacksider/deep-live-cam/resolve/main/gfpgan-1024.onnx",
}
HF_BUFFALO = "https://github.com/deepinsight/insightface/releases/download/model-zoo/buffalo_l.zip"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


class ColabUnavailable(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Low-level colab-cli wrapper (separate session; never touches 'rvc')
# ---------------------------------------------------------------------------
class _Colab:
    def __init__(self, account: int, session: str = SESSION, log=None) -> None:
        wc = _import_runtime()  # colab_runtime (VirtualLive) / legacy wincolab
        self.wc = wc
        self.account = int(account)
        self.session = session
        self.log = log or (lambda m: None)
        # Full argv prefix: [colab.exe] or [python, -c, 'from colab_cli.cli import main; main()']
        # when the pip launcher still points at the build machine's path.
        self.cmd = wc.colab_command()
        self.colab = self.cmd[0] if self.cmd else ""
        self.env = wc.account_env(self.account)

    def _run(self, args: Sequence[str], timeout: float = 120.0,
             stdin_text: Optional[str] = None, cwd: Optional[str] = None) -> Tuple[int, str]:
        t0 = time.time()
        if not self.cmd:
            return 1, "colab-cli не найден (voice/pycolab, runtime или PATH)"
        try:
            p = subprocess.run(
                list(self.cmd) + list(args), env=self.env,
                input=(stdin_text.encode("utf-8") if stdin_text is not None else None),
                capture_output=True, timeout=timeout, cwd=cwd,
                creationflags=NO_WINDOW,
            )
            out = (p.stdout or b"").decode("utf-8", "replace") + (p.stderr or b"").decode("utf-8", "replace")
            if os.environ.get("FACESWAP_COLAB_DEBUG"):
                self.log(f"colab-cli {' '.join(args[:3])} -> rc={p.returncode} {time.time()-t0:.1f}s")
            return p.returncode, out
        except subprocess.TimeoutExpired as exc:
            out = ""
            for s in (exc.stdout, exc.stderr):
                if isinstance(s, bytes):
                    out += s.decode("utf-8", "replace")
            return 124, out + f"\nTIMEOUT after {timeout:.0f}s"
        except Exception as exc:
            return 1, f"spawn failed: {exc!r}"

    def sessions(self) -> str:
        return self._run(["sessions"], timeout=60)[1]

    def status(self) -> str:
        rc, out = self._run(["status", "-s", self.session], timeout=60)
        if "Hardware: T4" in out:
            return "t4"
        if "Hardware:" in out:
            return "other"
        return "none"

    def new_t4(self, timeout: float = 300.0) -> Tuple[bool, str]:
        rc, out = self._run(["new", "-s", self.session, "--gpu", "T4"], timeout=timeout)
        if "503" in out or "capacity" in out.lower():
            return False, "нет свободной T4 (capacity/503)"
        if self.wc.is_transient(out):
            return False, "сеть: " + out.strip()[-120:]
        st = self.status()
        if st == "t4":
            return True, "created"
        return False, (out.strip()[-200:] or f"статус сессии: {st}")

    def exec(self, code: str, timeout: float = 300.0, retries: int = 2) -> str:
        """Run Python code in the session kernel (stdin). Returns raw output."""
        marker = "[[fs-exec-ok]]"
        script = code + f"\nprint('{marker}')\n"
        last = ""
        for attempt in range(1, retries + 1):
            rc, out = self._run(
                ["exec", "-s", self.session, "--timeout", str(int(timeout))],
                timeout=timeout + 60, stdin_text=script,
            )
            last = out
            if marker in out:
                return out
            if "Session '" in out or self.wc.is_transient(out):
                time.sleep(3)
                continue
            return out
        return last

    def exec_stream(self, code: str, timeout: float = 300.0,
                    on_line: Optional[Callable[[str, float], None]] = None) -> Tuple[int, str]:
        """Run code in the kernel and read stdout incrementally.

        colab-cli streams the kernel output line by line, so long jobs can
        report progress and be stopped locally without extra exec round-trips.
        ``on_line(line, elapsed_s)`` is called for every output line.
        Returns (returncode, full_output).
        """
        marker = "[[fs-exec-ok]]"
        script = code + f"\nprint('{marker}')\n"
        t0 = time.time()
        if not self.cmd:
            return 1, "colab-cli не найден (voice/pycolab, runtime или PATH)"
        try:
            proc = subprocess.Popen(
                list(self.cmd) + ["exec", "-s", self.session, "--timeout", str(int(timeout))],
                env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, creationflags=NO_WINDOW,
            )
        except Exception as exc:
            return 1, f"spawn failed: {exc!r}"
        try:
            proc.stdin.write(script.encode("utf-8"))
            proc.stdin.close()
        except Exception:
            pass
        buf: List[str] = []
        try:
            while True:
                if time.time() - t0 > timeout:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    buf.append(f"\nTIMEOUT after {timeout:.0f}s")
                    return 124, "".join(buf)
                line = proc.stdout.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").rstrip("\r\n")
                buf.append(text + "\n")
                if on_line is not None:
                    try:
                        on_line(text, time.time() - t0)
                    except Exception:
                        pass
            rc = proc.wait(timeout=15)
        except Exception as exc:
            try:
                proc.kill()
            except Exception:
                pass
            return 1, "".join(buf) + f"\nstream error: {exc!r}"
        return rc, "".join(buf)

    def upload(self, local: str, remote: str, timeout: float = 600.0) -> Tuple[bool, str]:
        rc, out = self._run(["upload", "-s", self.session, local, remote], timeout=timeout)
        return (rc == 0 or "Uploaded" in out), out.strip()[-300:]

    def download(self, remote: str, local: str, timeout: float = 600.0) -> Tuple[bool, str]:
        os.makedirs(os.path.dirname(os.path.abspath(local)), exist_ok=True)
        if os.path.exists(local):
            try:
                os.remove(local)
            except OSError:
                pass
        rc, out = self._run(["download", "-s", self.session, remote, local], timeout=timeout)
        ok = os.path.isfile(local) and os.path.getsize(local) > 0
        return ok, out.strip()[-300:]

    def stop(self) -> None:
        self._run(["stop", "-s", self.session], timeout=90)


# ---------------------------------------------------------------------------
# Backend
# ---------------------------------------------------------------------------
class ColabT4Backend:
    """Colab T4 backend with lazy setup, upload/download and status helpers."""

    def __init__(self, account: Optional[int] = None, session: str = SESSION,
                 log: Optional[Callable[[str], None]] = None,
                 models_dir: Optional[str] = None,
                 progress_cb: Optional[Callable[[float, str], None]] = None,
                 allow_hf_fallback: bool = True) -> None:
        self.account = int(account) if account else None
        self.session = session
        self.log = log or (lambda m: None)
        self.models_dir = models_dir or MODELS_DIR
        self.progress_cb = progress_cb or (lambda p, m: None)
        self.allow_hf_fallback = allow_hf_fallback
        self._cli: Optional[_Colab] = None
        self._ready = False
        self._busy = threading.Lock()
        self._remote_ready = False
        self._last_error = ""

    # -- discovery / session ------------------------------------------------
    def _accounts(self) -> List[int]:
        """Accounts to try for the legacy separate session.

        Order comes from colab_runtime.account_order() (fresh accounts first,
        cooled ones last; no hardcoded per-user account numbers) so the
        separate backend and the shared T4 share the same account policy.
        """
        try:
            wc = _import_runtime()
            nums = [a["n"] for a in wc.list_accounts()]
        except Exception:
            return []
        if self.account:
            return [self.account] if self.account in nums else []
        try:
            order = [n for n in wc.account_order() if n in nums]
        except Exception:
            order = []
        # any extra accounts not returned by account_order
        order += [n for n in sorted(nums) if n not in order]
        return order

    def status(self) -> Dict[str, object]:
        """Non-blocking-ish status: which account has the T4 'faceswap' session."""
        info = {"available": False, "reason": "", "account": None,
                "session": self.session, "gpu": "", "accounts": []}
        accts = self._accounts()
        info["accounts"] = accts
        if not accts:
            info["reason"] = "Не найдены аккаунты Colab (voice/accounts)."
            return info
        # Check the already chosen/connected account first, then the rest.
        prefer = []
        if self.account:
            prefer.append(self.account)
        prefer += [n for n in accts if n not in prefer]
        for n in prefer:
            try:
                cli = _Colab(n, self.session, self.log)
                st = cli.status()
            except Exception as exc:
                info["reason"] = f"colab-cli недоступен: {exc}"
                continue
            if st == "t4":
                info.update(available=True, account=n, gpu="T4")
                self._cli = cli
                self.account = n
                self._ready = True
                info["reason"] = f"T4 сессия '{self.session}' активна (аккаунт {n})"
                return info
        info["reason"] = (
            "Сессия T4 ещё не создана. Нажмите «Обработать в Colab» — "
            "она будет создана автоматически (1–3 мин)."
        )
        return info

    def ensure_ready(self, timeout: float = 240.0) -> Tuple[bool, str]:
        """Find or create a T4 session named ``self.session``; returns (ok, reason)."""
        if self._ready and self._cli is not None and self._cli.status() == "t4":
            return True, "reused"
        accts = self._accounts()
        if not accts:
            return False, "Не найдены аккаунты Colab (voice/accounts)."
        deadline = time.time() + timeout
        errors: List[str] = []
        for n in accts:
            if time.time() > deadline:
                break
            try:
                cli = _Colab(n, self.session, self.log)
            except Exception as exc:
                errors.append(f"{n}: {exc}")
                continue
            st = cli.status()
            if st == "t4":
                self._cli, self.account, self._ready = cli, n, True
                self.log(f"Colab: используется готовая T4 сессия '{self.session}' (аккаунт {n})")
                return True, "reused"
            if n == 3 and any(a != 3 for a in accts):
                # Account 3 may host the live RVC session — don't spend it on
                # faceswap unless it is the only option.
                continue
            self.log(f"Colab: создаю T4 сессию '{self.session}' на аккаунте {n}…")
            ok, why = cli.new_t4(timeout=min(300.0, max(60.0, deadline - time.time())))
            if ok:
                self._cli, self.account, self._ready = cli, n, True
                self.log(f"Colab: T4 готова (аккаунт {n})")
                return True, "created"
            errors.append(f"{n}: {why}")
            self.log(f"Colab: аккаунт {n} — {why}")
        return False, "Не удалось получить T4: " + "; ".join(errors[-3:]) if errors else "T4 недоступна"

    # -- remote bootstrap ----------------------------------------------------
    def _bootstrap_remote(self, need_enhancer: bool, timeout: float = 420.0) -> Tuple[bool, str]:
        """Install packages, download/upload models, upload worker scripts."""
        if self._remote_ready:
            # Still verify the worker is there (session may have been recreated)
            out = self._cli.exec("import os; print('READY', os.path.isfile('/content/faceswap/fs_worker.py'))", timeout=60, retries=1)
            if "READY True" in out:
                return True, "reused"
            self._remote_ready = False

        self.progress_cb(0.02, "Colab: подготовка окружения (insightface, onnxruntime-gpu)…")
        code = r'''
import os, sys, shutil, subprocess, json, time
print("BOOT py", sys.version.split()[0])
def have(m):
    try:
        mod = __import__(m); return getattr(mod, "__version__", "?")
    except Exception:
        return None
need = {}
for m in ("insightface", "cv2", "numpy", "PIL", "onnx"):
    v = have(m); need[m] = v
    print("PKG", m, v)
if need["insightface"] is None or need["onnx"] is None:
    print("INSTALLING insightface...", flush=True)
    t0 = time.time()
    r = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "insightface", "onnx"],
                       capture_output=True, text=True)
    print("PIP1 rc", r.returncode, "in", round(time.time()-t0, 1), "s", (r.stderr or "")[-300:])
# The Colab image ships a CPU-only onnxruntime 1.32 that shadows onnxruntime-gpu.
# Install a clean CUDA build into an isolated dir and prepend it to sys.path.
ORT_DIR = "/content/fs_ort"
if not (os.path.isdir(ORT_DIR + "/onnxruntime") and os.path.isfile(ORT_DIR + "/onnxruntime/capi/libonnxruntime_providers_cuda.so")):
    print("INSTALLING onnxruntime-gpu ->", ORT_DIR, flush=True)
    t0 = time.time()
    r = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--no-deps", "--target", ORT_DIR,
                        "onnxruntime-gpu==1.32.0"], capture_output=True, text=True)
    print("PIP2 rc", r.returncode, "in", round(time.time()-t0, 1), "s", (r.stderr or "")[-300:])
if ORT_DIR not in sys.path:
    sys.path.insert(0, ORT_DIR)
import onnxruntime as ort
print("ORT", ort.__version__, ort.__file__, ort.get_available_providers())
# Preload CUDA/cuDNN shipped with the Colab torch image so ORT finds them.
try:
    ort.preload_dlls()
    print("PRELOAD ok")
except Exception as e:
    print("PRELOAD err", repr(e)[:200])
print("ORT2", ort.get_available_providers())
import torch
print("CUDA", torch.cuda.is_available(), torch.cuda.get_device_name(0) if torch.cuda.is_available() else "none")
'''
        out = self._cli.exec(code, timeout=timeout)
        if "[[fs-exec-ok]]" not in out:
            return False, "Colab bootstrap: " + out.strip()[-300:]
        if "CUDAExecutionProvider" not in out:
            self.log("Colab: предупреждение — CUDA-провайдер не виден: " + out.strip()[-300:])
        self.log("Colab: окружение готово")

        # Models: try reverse tunnel (127.0.0.1:19000 -> PC) first, then HF.
        os.makedirs(self.models_dir, exist_ok=True)
        local_swapper = os.path.join(self.models_dir, "inswapper_128.onnx")
        local_gfpgan = os.path.join(self.models_dir, "gfpgan-1024.onnx")
        missing_local = []
        if not os.path.isfile(local_swapper):
            missing_local.append("inswapper_128.onnx")
        if need_enhancer and not os.path.isfile(local_gfpgan):
            missing_local.append("gfpgan-1024.onnx")
        if missing_local:
            return False, f"Нет локальных моделей: {', '.join(missing_local)}"

        self.progress_cb(0.06, "Colab: передача моделей (inswapper + buffalo_l)…")
        code = r'''
import os, time, urllib.request, zipfile
ROOT = "/content/faceswap"
MODELS = ROOT + "/models"
WORK = ROOT + "/work"
OUT = ROOT + "/out"
for d in (MODELS, WORK, OUT): os.makedirs(d, exist_ok=True)
def pull(url, dst, want, timeout=180):
    if os.path.isfile(dst) and os.path.getsize(dst) == want:
        print("SKIP", os.path.basename(dst), want); return True
    tmp = dst + ".part"
    for k in range(4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r, open(tmp, "wb") as f:
                while True:
                    b = r.read(1 << 20)
                    if not b: break
                    f.write(b)
            if os.path.getsize(tmp) != want:
                raise IOError("size %d != %d" % (os.path.getsize(tmp), want))
            os.replace(tmp, dst); print("PULLED", os.path.basename(dst), want); return True
        except Exception as e:
            print("ERR", os.path.basename(dst), repr(e)); time.sleep(2)
    return False

# 1) models via PC reverse tunnel (VirtualLive file server on 19000)
pc = "http://127.0.0.1:19000/faceswap/models/"
ok1 = pull(pc + "inswapper_128.onnx", MODELS + "/inswapper_128.onnx", 554253681)
ok2 = True
if NEED_ENHANCER:
    ok2 = pull(pc + "gfpgan-1024.onnx", MODELS + "/gfpgan-1024.onnx", 365875079)
# 2) fallback: HuggingFace direct
if not ok1:
    ok1 = pull("https://huggingface.co/hacksider/deep-live-cam/resolve/main/inswapper_128.onnx",
               MODELS + "/inswapper_128.onnx", 554253681)
if NEED_ENHANCER and not ok2:
    ok2 = pull("https://huggingface.co/hacksider/deep-live-cam/resolve/main/gfpgan-1024.onnx",
               MODELS + "/gfpgan-1024.onnx", 365875079)
# 3) buffalo_l: try PC tunnel first, then github
bdir = MODELS + "/buffalo_l"
if not (os.path.isfile(bdir + "/det_10g.onnx") and os.path.isfile(bdir + "/w600k_r50.onnx")):
    z = WORK + "/buffalo_l.zip"
    okb = pull(pc + "buffalo_l.zip", z, 288621354)
    if not okb:
        okb = pull("https://github.com/deepinsight/insightface/releases/download/model-zoo/buffalo_l.zip",
                   z, 288621354)
    if okb:
        with zipfile.ZipFile(z) as zf: zf.extractall(bdir)
print("MODELS", sorted(os.listdir(MODELS)))
print("BUFFALO", sorted(os.listdir(bdir)) if os.path.isdir(bdir) else "none")
print("FINAL", bool(ok1 and ok2 and os.path.isfile(bdir + "/det_10g.onnx")))
'''
        code = code.replace("NEED_ENHANCER", "True" if need_enhancer else "False")
        out = self._cli.exec(code, timeout=timeout + 120)
        if "FINAL True" not in out:
            return False, "Colab: не удалось получить модели: " + out.strip()[-400:]
        self.log("Colab: модели на месте (inswapper_128, buffalo_l" + (", gfpgan-1024" if need_enhancer else "") + ")")

        # Upload worker scripts (blending.py + colab_worker.py + engine-lite).
        self.progress_cb(0.10, "Colab: загрузка скриптов…")
        for local_name, remote_name in (
            ("blending.py", "blending.py"),
            ("colab_worker.py", "fs_worker.py"),
        ):
            local = os.path.join(BASE_DIR, local_name)
            if not os.path.isfile(local):
                return False, f"нет локального файла {local_name}"
            ok, msg = self._cli.upload(local, f"{REMOTE_ROOT}/{remote_name}", timeout=120)
            if not ok:
                return False, f"upload {local_name}: {msg}"
        self._remote_ready = True
        return True, "ready"

    # -- helpers -------------------------------------------------------------
    @staticmethod
    def _make_job(job: Dict[str, object]) -> str:
        return json.dumps(job, ensure_ascii=False)

    def _upload_media(self, local_paths: Sequence[Tuple[str, str]]) -> Tuple[bool, str]:
        for local, remote in local_paths:
            self.progress_cb(0.14, f"Colab: загрузка {os.path.basename(local)} ({os.path.getsize(local)//1024} КБ)…")
            ok, msg = self._cli.upload(local, remote, timeout=900)
            if not ok:
                return False, f"upload {os.path.basename(local)}: {msg}"
        return True, ""

    # -- remote job (streamed) -----------------------------------------------
    def _remote_job(self, job: Dict[str, object], timeout: float,
                    poll_start: float = 0.2) -> Dict[str, object]:
        """Run the worker on the VM and stream its progress back via exec stdout.

        One colab-cli exec is used for the whole job: progress arrives as
        ``FSSTATUS {json}`` lines (no polling round-trips, so a warm photo takes
        ~5 s instead of 60 s). Cancellation is written to a flag file by a
        helper thread while the worker polls it.
        """
        if self._cancelled():
            return {"ok": False, "error": "Отменено", "cancelled": True}
        job_json = json.dumps(job, ensure_ascii=False)
        runner = (
            "import json, os, subprocess, sys, time\n"
            f"job = json.loads({job_json!r})\n"
            "W = '/content/faceswap/work'\n"
            "os.makedirs(W, exist_ok=True)\n"
            "open(W + '/job.json', 'w', encoding='utf-8').write(json.dumps(job, ensure_ascii=False))\n"
            "for f in ('status.json', 'cancel'):\n"
            "    try: os.remove(W + '/' + f)\n"
            "    except OSError: pass\n"
            "env = dict(os.environ); env['PYTHONPATH'] = '/content/fs_ort:/content/faceswap'\n"
            "log = open(W + '/worker.log', 'a', encoding='utf-8')\n"
            "p = subprocess.Popen([sys.executable, '/content/faceswap/fs_worker.py', W + '/job.json'],\n"
            "                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, cwd='/content/faceswap', text=True, bufsize=1)\n"
            "open(W + '/worker.pid', 'w').write(str(p.pid))\n"
            "for line in p.stdout:\n"
            "    log.write(line); log.flush()\n"
            "    print(line, end='', flush=True)\n"
            "rc = p.wait()\n"
            "print('WORKER_RC', rc, flush=True)\n"
        )
        cancel_flag = {"sent": False}
        stop_watch = threading.Event()

        def cancel_watcher() -> None:
            # While the main exec is busy, a short second exec can still write
            # the cancel flag; the worker checks it between frames.
            while not stop_watch.is_set():
                if self._cancelled() and not cancel_flag["sent"]:
                    cancel_flag["sent"] = True
                    try:
                        self._cli.exec(
                            "open('/content/faceswap/work/cancel', 'w').write('1'); print('CANCEL')",
                            timeout=15, retries=1)
                    except Exception:
                        pass
                stop_watch.wait(0.7)

        watcher = threading.Thread(target=cancel_watcher, name="faceswap-cancel", daemon=True)
        watcher.start()
        final: Dict[str, object] = {}
        last_progress = {"p": -1.0, "msg": ""}

        def on_line(line: str, elapsed: float) -> None:
            nonlocal final
            if line.startswith("FSSTATUS "):
                try:
                    st = json.loads(line[len("FSSTATUS "):].strip())
                except Exception:
                    return
                p = float(st.get("progress", 0.0))
                msg = str(st.get("message", ""))
                if msg and (abs(p - last_progress["p"]) > 0.004 or msg != last_progress["msg"]):
                    last_progress["p"], last_progress["msg"] = p, msg
                    self.progress_cb(min(0.95, 0.15 + 0.80 * p), msg)
                if st.get("done"):
                    final = st

        try:
            rc, out = self._cli.exec_stream(runner, timeout=timeout, on_line=on_line)
        finally:
            stop_watch.set()
        if not final:
            # worker may have died before writing a final status
            tail = out.strip()[-500:]
            if cancel_flag["sent"] or "Отменено" in out:
                return {"ok": False, "error": "Отменено", "cancelled": True}
            return {"ok": False, "error": f"Colab воркер не завершился (rc={rc}): {tail}"}
        return final

    def _cancelled(self) -> bool:
        ev = getattr(self, "cancel_event", None)
        return bool(ev is not None and ev.is_set())

    def _download_result(self, remote: str, local: str) -> Tuple[bool, str]:
        self.progress_cb(0.96, "Colab: скачивание результата…")
        return self._cli.download(remote, local, timeout=900)

    # -- public operations ---------------------------------------------------
    def swap_photo(
        self,
        src_img_path: str,
        target_path: str,
        out_path: str,
        which: str = "largest",
        enhancer: bool = False,
        face_index: int = 0,
        progress_cb: Optional[Callable[[float, str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        timeout: float = 420.0,
    ) -> Dict[str, object]:
        t0 = time.time()
        self.progress_cb = progress_cb or self.progress_cb
        self.cancel_event = cancel_event
        res: Dict[str, object] = {"ok": False, "output_path": out_path, "backend": "colab",
                                  "error": "", "elapsed_s": 0.0, "providers": ""}
        with self._busy:
            try:
                ok, why = self.ensure_ready()
                if not ok:
                    res["error"] = why
                    return res
                ok, why = self._bootstrap_remote(need_enhancer=enhancer)
                if not ok:
                    res["error"] = why
                    return res
                os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
                remote_src = f"{REMOTE_WORK}/src{os.path.splitext(src_img_path)[1].lower() or '.jpg'}"
                remote_dst = f"{REMOTE_WORK}/dst{os.path.splitext(target_path)[1].lower() or '.jpg'}"
                remote_out = f"{REMOTE_OUT}/result{os.path.splitext(out_path)[1].lower() or '.jpg'}"
                ok, why = self._upload_media([(src_img_path, remote_src), (target_path, remote_dst)])
                if not ok:
                    res["error"] = why
                    return res
                job = {
                    "mode": "photo", "src": remote_src, "dst": remote_dst, "out": remote_out,
                    "which": which, "det_size": 640, "face_index": int(face_index),
                    "enhancer": bool(enhancer), "models": REMOTE_MODELS,
                    "root": REMOTE_ROOT + "/models",
                }
                st = self._remote_job(job, timeout=timeout)
                if not st.get("ok"):
                    res["error"] = str(st.get("error", "ошибка Colab"))
                    res["cancelled"] = bool(st.get("cancelled"))
                    return res
                ok, why = self._download_result(remote_out, out_path)
                if not ok:
                    res["error"] = f"download результата: {why}"
                    return res
                res.update(
                    ok=True, elapsed_s=time.time() - t0,
                    providers=str(st.get("providers", "")),
                    message=str(st.get("message", "")),
                    faces_swapped=int(st.get("faces_swapped", 0) or 0),
                )
                self.progress_cb(1.0, f"Colab: готово за {res['elapsed_s']:.1f} с")
                return res
            except Exception as exc:
                res["error"] = f"{type(exc).__name__}: {exc}"
                res["elapsed_s"] = time.time() - t0
                return res

    def swap_video(
        self,
        src_img_path: str,
        target_video: str,
        out_video: str,
        which: str = "largest",
        enhancer: bool = False,
        detect_every: int = 2,
        face_index: int = 0,
        progress_cb: Optional[Callable[[float, str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        timeout: float = 1800.0,
    ) -> Dict[str, object]:
        t0 = time.time()
        self.progress_cb = progress_cb or self.progress_cb
        self.cancel_event = cancel_event
        res: Dict[str, object] = {"ok": False, "output_path": out_video, "backend": "colab",
                                  "error": "", "elapsed_s": 0.0, "providers": "", "fps": 0.0}
        with self._busy:
            try:
                ok, why = self.ensure_ready()
                if not ok:
                    res["error"] = why
                    return res
                ok, why = self._bootstrap_remote(need_enhancer=enhancer)
                if not ok:
                    res["error"] = why
                    return res
                os.makedirs(os.path.dirname(os.path.abspath(out_video)), exist_ok=True)
                ext_src = os.path.splitext(src_img_path)[1].lower() or ".jpg"
                ext_vid = os.path.splitext(target_video)[1].lower() or ".mp4"
                remote_src = f"{REMOTE_WORK}/src{ext_src}"
                remote_vid = f"{REMOTE_WORK}/target{ext_vid}"
                remote_out = f"{REMOTE_OUT}/video.mp4"
                ok, why = self._upload_media([(src_img_path, remote_src), (target_video, remote_vid)])
                if not ok:
                    res["error"] = why
                    return res
                job = {
                    "mode": "video", "src": remote_src, "target": remote_vid, "out": remote_out,
                    "which": which, "det_size": 640, "detect_every": int(detect_every),
                    "face_index": int(face_index), "enhancer": bool(enhancer),
                    "models": REMOTE_MODELS, "root": REMOTE_ROOT + "/models",
                }
                st = self._remote_job(job, timeout=timeout)
                if not st.get("ok"):
                    res["error"] = str(st.get("error", "ошибка Colab"))
                    res["cancelled"] = bool(st.get("cancelled"))
                    return res
                ok, why = self._download_result(remote_out, out_video)
                if not ok:
                    res["error"] = f"download результата: {why}"
                    return res
                res.update(
                    ok=True, elapsed_s=time.time() - t0,
                    providers=str(st.get("providers", "")),
                    message=str(st.get("message", "")),
                    frames=int(st.get("frames", 0) or 0),
                    fps=float(st.get("fps", 0.0) or 0.0),
                )
                self.progress_cb(1.0, f"Colab: готово за {res['elapsed_s']:.1f} с")
                return res
            except Exception as exc:
                res["error"] = f"{type(exc).__name__}: {exc}"
                res["elapsed_s"] = time.time() - t0
                return res

    def stop(self) -> None:
        try:
            if self._cli is not None:
                self._cli.stop()
                self.log(f"Colab: сессия '{self.session}' остановлена")
        except Exception:
            pass
        self._ready = False
        self._remote_ready = False


def current_backend_status(account: Optional[int] = None) -> Dict[str, object]:
    return ColabT4Backend(account=account).status()


__all__ = ["ColabT4Backend", "ColabUnavailable", "current_backend_status", "SESSION"]
