# -*- coding: utf-8 -*-
"""Shared-T4 backend: face swap on the SAME Colab T4 as the RVC voice changer.

Instead of opening a second T4 session ("faceswap"), this backend attaches to
the runtime/tunnel already used by the RVC launcher (``rvc`` session, tunnel on
127.0.0.1:8788).  The RVC server (``server_streaming.py``) auto-detects the
co-located face-swap HTTP service on 127.0.0.1:8766 and proxies ``/fs/*`` to it,
so ONE T4 and ONE SSH tunnel serve both programs:

    PC  --- 8788 (ssh tunnel) ---> runtime 8765 server_streaming.py
                                          ├── /convert  (RVC voice, ONNX CUDA)
                                          └── /fs/* ──> 127.0.0.1:8766 fs_service.py
                                                             (inswapper + GFPGAN CUDA)

Behaviour:
  * ``status()`` is fast (HTTP only) and reports whether the shared runtime and
    the face-swap service are live.
  * ``ensure_ready()``: if the RVC T4/tunnel is not up, it is created with
    ``colab_runtime.bringup`` (which reuses any live T4 fast path, so starting
    Face Swap first and RVC second, or vice versa, ends up on ONE T4).  Then it
    makes sure the face-swap service is started in that runtime and the models
    are loaded.
  * If the shared runtime cannot be reached, raises ``ColabUnavailable``; the UI
    reports an honest error and offers local mode.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Dict, Optional, Tuple

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WS_ROOT = os.path.dirname(BASE_DIR)
# The voice module lives in <root>/voice (was rvc-cloud in the old layout).
RVC_CLOUD = os.environ.get("VL_VOICE_DIR") or os.path.join(WS_ROOT, "voice")
if RVC_CLOUD not in sys.path:
    sys.path.insert(0, RVC_CLOUD)

try:
    import colab_runtime as wc  # noqa: E402  (VirtualLive name)
except Exception:  # pragma: no cover - legacy name fallback
    import wincolab as wc  # type: ignore[no-redef]  # noqa: E402

TUNNEL_PORT = 8788
REMOTE_ROOT = "/content/faceswap"
REMOTE_WORK = REMOTE_ROOT + "/work"
REMOTE_OUT = REMOTE_ROOT + "/out"
SESSION = "rvc"
FS_HEALTH_TIMEOUT = 5.0


def _default_voice_id() -> str:
    """Voice to bring up the shared T4 with: the registry default (or '').

    The hardcoded legacy id is gone: the voice is read from the voice registry
    (``voice/voices/voices.json``) via ``voices.default_voice()``, or from
    ``VL_BOOT_VOICE`` / ``RVC_BOOT_VOICE`` when set explicitly.
    """
    for cand in ("VL_BOOT_VOICE", "RVC_BOOT_VOICE"):
        val = (os.environ.get(cand) or "").strip()
        if val:
            return val
    try:
        wc_mod = sys.modules.get("voices")
        if wc_mod is None:
            import voices as wc_mod  # noqa: F401  (voice library next to colab_runtime)
        if hasattr(wc_mod, "default_voice"):
            return str(wc_mod.default_voice() or "")
    except Exception:
        pass
    return ""


class ColabUnavailable(RuntimeError):
    pass


def _url(path: str, base: Optional[str] = None) -> str:
    return (base or ("http://127.0.0.1:%d" % TUNNEL_PORT)) + path


def http_json(method: str, path: str, body=None, timeout: float = 10.0,
              base: Optional[str] = None) -> Tuple[int, dict]:
    data = None
    headers = {"Connection": "close"}
    if body is not None:
        if isinstance(body, (bytes, bytearray)):
            data = bytes(body)
        elif isinstance(body, str):
            data = body.encode("utf-8")
        else:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
    req = urllib.request.Request(_url(path, base), data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            try:
                return r.status, json.loads(raw.decode("utf-8", "replace"))
            except Exception:
                return r.status, {"ok": False, "error": raw[:200].decode("utf-8", "replace")}
    except urllib.error.HTTPError as e:
        raw = e.read() if hasattr(e, "read") else b""
        try:
            return e.code, json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            return e.code, {"ok": False, "error": raw[:200].decode("utf-8", "replace")}
    except Exception as exc:  # noqa: BLE001
        return 0, {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}


def _post_bytes(path: str, data: bytes, timeout: float = 300.0) -> Tuple[int, dict]:
    req = urllib.request.Request(_url(path), data=data, method="POST",
                                 headers={"Content-Type": "application/octet-stream",
                                          "Content-Length": str(len(data)),
                                          "Connection": "close"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, _maybe_json(raw)
    except urllib.error.HTTPError as e:
        raw = e.read() if hasattr(e, "read") else b""
        return e.code, _maybe_json(raw)
    except Exception as exc:  # noqa: BLE001
        return 0, {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}


def _maybe_json(raw: bytes) -> dict:
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return {"ok": False, "error": raw[:200].decode("utf-8", "replace")}


def _download(path: str, out_path: str, timeout: float = 900.0) -> bool:
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    tmp = out_path + ".part"
    try:
        req = urllib.request.Request(_url(path), headers={"Connection": "close"})
        with urllib.request.urlopen(req, timeout=timeout) as r, open(tmp, "wb") as f:
            while True:
                b = r.read(1 << 20)
                if not b:
                    break
                f.write(b)
        if os.path.getsize(tmp) <= 0:
            os.remove(tmp)
            return False
        os.replace(tmp, out_path)
        return True
    except Exception:  # noqa: BLE001
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False


def _rvc_health(base: Optional[str] = None) -> Optional[dict]:
    code, body = http_json("GET", "/health", timeout=6.0, base=base)
    if code == 200 and body.get("ok"):
        return body
    return None


def _fs_health(base: Optional[str] = None) -> Optional[dict]:
    """Face-swap service health, read through the RVC server's /fs proxy."""
    code, body = http_json("GET", "/fs/health", timeout=8.0, base=base)
    if code == 200 and body.get("ok"):
        return body
    return None


class SharedColabBackend:
    """Face swap on the RVC T4 (one shared server for voice + face swap)."""

    def __init__(self, log: Optional[Callable[[str], None]] = None,
                 progress_cb: Optional[Callable[[float, str], None]] = None,
                 account: Optional[int] = None) -> None:
        self.log = log or (lambda m: None)
        self.progress_cb = progress_cb or (lambda p, m: None)
        self.account = account
        self.cancel_event: Optional[threading.Event] = None
        self._busy = threading.Lock()
        self._ready = False
        self._fs_ready = False
        self._last_status: Dict[str, object] = {}

    # -- status --------------------------------------------------------------
    def status(self) -> Dict[str, object]:
        """Fast, non-blocking status for the UI badge."""
        st: Dict[str, object] = {
            "backend": "shared", "available": False, "reason": "",
            "account": 0, "session": SESSION, "tunnel": False,
            "rvc_ready": False, "fs_ready": False, "fs_loaded": False,
            "loading": False, "providers": [], "gpu": "T4",
        }
        try:
            tunnel = wc.tunnel_listening(TUNNEL_PORT)
            st["tunnel"] = bool(tunnel)
            if not tunnel:
                st["reason"] = "T4 ещё не запущена"
                self._last_status = st
                return st
            h = _rvc_health()
            if not h:
                st["reason"] = "туннель есть, сервер не отвечает"
                self._last_status = st
                return st
            st["rvc_ready"] = bool(h.get("ready"))
            st["account"] = int(wc.active_account() or 0)
            st["voice"] = h.get("voice") or ""
            fs = _fs_health()
            if fs:
                st["fs_ready"] = bool(fs.get("ready") or fs.get("loaded"))
                st["fs_loaded"] = bool(fs.get("loaded"))
                st["loading"] = bool(fs.get("loading"))
                st["providers"] = fs.get("providers") or []
                st["available"] = bool(st["fs_ready"])
                if not st["available"]:
                    st["reason"] = "сервис замены лиц запущен, модели ещё загружаются"
            else:
                attach = h.get("fs_attached")
                st["reason"] = ("RVC-сервер работает, сервис замены лиц ещё не подключён"
                                if not attach else "сервис замены лиц не отвечает")
                if attach:
                    st["fs_attached"] = True
            self._last_status = st
            return st
        except Exception as exc:  # noqa: BLE001
            st["reason"] = "ошибка проверки: %r" % (exc,)
            self._last_status = st
            return st

    # -- bring-up ------------------------------------------------------------
    def _start_shared_runtime(self) -> Tuple[bool, str]:
        """Create/reuse the RVC T4 (same session & tunnel) if it is not live."""
        if wc.tunnel_listening(TUNNEL_PORT):
            h = _rvc_health()
            if h and h.get("ready"):
                return True, "T4 уже запущена (общий сервер)"
        self.log("Общий сервер: поднимаю Colab T4 (перебор аккаунтов, 1–3 мин)…")
        self.progress_cb(0.02, "Поднимаю общий Colab T4…")
        voice_id = _default_voice_id()
        # bringup() returns {"ok","account","url","voice","error"} and internally
        # uses colab_runtime.account_order() (no hardcoded account order here).
        res = wc.bringup(0, voice_id, log=self.log, parallel=True)
        if not res.get("ok"):
            return False, str(res.get("error") or "не удалось поднять Colab T4")
        acc = int(res.get("account") or 0)
        self.account = acc or self.account
        self.log("Общий сервер готов: аккаунт %s" % self.account)
        return True, "ok"

    def _ensure_fs_service(self) -> Tuple[bool, str]:
        """Make sure fs_service.py runs in the runtime and its models are loaded."""
        fs = _fs_health()
        if fs and (fs.get("ready") or fs.get("loaded")):
            self._fs_ready = True
            return True, "ready"
        # Make sure the PC-side static server (19000) is up and the DLC bundle
        # zip is built so fs_bootstrap can pull the real Deep-Live-Cam pipeline
        # (best effort: it degrades to the legacy dlc_look path when missing).
        try:
            wc.ensure_file_servers(log=self.log)
        except Exception as exc:  # noqa: BLE001
            self.log("файловый сервер 19000: %r" % (exc,))
        try:
            wc.ensure_fs_bundle(log=self.log)
        except Exception as exc:  # noqa: BLE001
            self.log("DLC bundle: %r" % (exc,))
        # Ask the runtime to start/attach the face-swap service (pulls sources
        # from the PC if needed; models are pulled lazily by the service).
        self.progress_cb(0.06, "Подключаю сервис замены лиц к общему T4…")
        script = (
            "import subprocess, sys, os\n"
            "p = '/content/fs_bootstrap.py'\n"
            "if os.path.isfile(p):\n"
            "    r = subprocess.run([sys.executable, '-u', p], capture_output=True, text=True, timeout=280)\n"
            "    print((r.stdout or '')[-1500:])\n"
            "    print('FS_BOOT_RC', r.returncode)\n"
            "else:\n"
            "    print('FS_BOOT_MISSING')\n"
        )
        out = wc.vm_exec(self.account or wc.active_account() or 0, script, timeout=300, retries=2) or ""
        self.log("fs bootstrap: " + " | ".join(
            ln for ln in out.splitlines() if ln.startswith(("FS_", "[", "pulled", "sources"))
        )[-400:])
        fs = _fs_health()
        if fs is None:
            # Maybe the bootstrap needs the enhanced model pushed later; report.
            return False, "сервис замены лиц не подключился к общему T4"
        return True, "started"

    def _load_models(self, enhancer: bool) -> Tuple[bool, str]:
        """POST /fs/load and wait (models are pulled once, ~1–3 min over tunnel)."""
        fs = _fs_health()
        if fs and fs.get("loaded") and not fs.get("loading"):
            self._fs_ready = True
            return True, "ready"
        self.progress_cb(0.08, "Загрузка моделей замены лиц на T4 (первый раз ~1–3 мин)…")
        code, body = http_json("POST", "/fs/load", {"enhancer": bool(enhancer)}, timeout=30.0)
        self.log("fs/load: %s %s" % (code, str(body.get("error") or body.get("ok") or "")[:120]))
        t0 = time.time()
        last = 0.0
        while time.time() - t0 < 900:
            fs = _fs_health()
            if fs:
                if fs.get("ready") or fs.get("loaded"):
                    self._fs_ready = True
                    return True, "ready"
                err = str(fs.get("error") or "")
                if err and not fs.get("loading"):
                    return False, "загрузка моделей на T4: " + err[:200]
            if time.time() - last > 10:
                last = time.time()
                self.progress_cb(0.10, "Загрузка моделей замены лиц на T4… %.0f с" % (time.time() - t0))
            time.sleep(1.5)
        return False, "модели замены лиц не загрузились за 15 мин"

    def ensure_ready(self, enhancer: bool = False, timeout: float = 240.0) -> Tuple[bool, str]:
        ok, why = self._start_shared_runtime()
        if not ok:
            return False, why
        ok, why = self._ensure_fs_service()
        if not ok:
            return False, why
        ok, why = self._load_models(enhancer)
        if not ok:
            return False, why
        return True, "ready"

    # -- uploads / jobs ------------------------------------------------------
    def _upload(self, local_path: str, name: str) -> Tuple[bool, str]:
        try:
            data = open(local_path, "rb").read()
        except Exception as exc:  # noqa: BLE001
            return False, "чтение %s: %r" % (os.path.basename(local_path), exc)
        code, body = _post_bytes("/fs/upload?name=" + urllib.parse.quote(name), data, timeout=900.0)
        if code == 200 and body.get("ok"):
            return True, str(body.get("path") or ("work/" + name))
        return False, "upload %s: %s" % (name, body.get("error") or ("HTTP %s" % code))

    def _look_dict(self, look) -> Optional[dict]:
        if look is None:
            return None
        try:
            if hasattr(look, "to_dict"):
                return look.to_dict()
            if isinstance(look, dict):
                return dict(look)
            from dataclasses import asdict
            return asdict(look)
        except Exception:  # noqa: BLE001
            return None

    def _run_job(self, job: Dict[str, object], out_path: str, timeout: float,
                 start_progress: float = 0.16) -> Dict[str, object]:
        """POST /fs/job, poll /fs/job?id=..., download the result."""
        t0 = time.time()
        code, body = http_json("POST", "/fs/job", job, timeout=60.0)
        if code != 200 or not body.get("ok"):
            return {"ok": False, "error": str(body.get("error") or ("HTTP %s" % code)),
                    "cancelled": False, "elapsed_s": time.time() - t0}
        job_id = str(body.get("id") or "")
        last_p = -1.0
        last_log = 0.0
        cancel_sent = False
        while True:
            if time.time() - t0 > timeout:
                http_json("POST", "/fs/cancel?id=" + urllib.parse.quote(job_id), timeout=10.0)
                return {"ok": False, "error": "таймаут ожидания T4", "elapsed_s": time.time() - t0,
                        "cancelled": False}
            if self.cancel_event is not None and self.cancel_event.is_set() and not cancel_sent:
                cancel_sent = True
                http_json("POST", "/fs/cancel?id=" + urllib.parse.quote(job_id), timeout=10.0)
            code, st = http_json("GET", "/fs/job?id=" + urllib.parse.quote(job_id), timeout=15.0)
            if code != 200:
                time.sleep(0.6)
                continue
            state = str(st.get("state") or "")
            prog = st.get("progress")
            try:
                p = float(prog) if prog is not None else 0.0
            except Exception:  # noqa: BLE001
                p = 0.0
            if p < 0:
                p = 0.0
            if p > 1.0:
                p = p / 100.0
            p = max(0.0, min(1.0, p))
            mapped = start_progress + (0.97 - start_progress) * p
            msg = str(st.get("message") or "")
            if mapped > last_p + 0.01 or (msg and time.time() - last_log > 1.5):
                last_p = mapped
                last_log = time.time()
                self.progress_cb(mapped, msg or "T4: обработка…")
            if state == "done":
                res = dict(st.get("result") or {})
                res["ok"] = True
                res["elapsed_s"] = float(res.get("elapsed_s") or (time.time() - t0))
                result_path = str(res.get("out") or "")
                if result_path:
                    ok = _download("/fs/download?name=" + urllib.parse.quote(result_path), out_path)
                    if not ok and "/" in result_path:
                        ok = _download("/fs/download?name=" + urllib.parse.quote(result_path.split("/")[-1]),
                                       out_path)
                    if not ok:
                        return {"ok": False, "error": "не удалось скачать результат с T4",
                                "elapsed_s": time.time() - t0}
                self.progress_cb(1.0, "Готово (общий T4)")
                return res
            if state == "error":
                return {"ok": False, "error": str(st.get("error") or st.get("message") or "ошибка T4"),
                        "elapsed_s": time.time() - t0}
            if state == "cancelled":
                return {"ok": False, "error": "Отменено", "cancelled": True,
                        "elapsed_s": time.time() - t0}
            time.sleep(0.4)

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
        timeout: float = 900.0,
        look=None,
    ) -> Dict[str, object]:
        t0 = time.time()
        self.progress_cb = progress_cb or self.progress_cb
        self.cancel_event = cancel_event
        res: Dict[str, object] = {"ok": False, "output_path": out_path, "backend": "shared",
                                  "error": "", "elapsed_s": 0.0, "providers": ""}
        with self._busy:
            try:
                ok, why = self.ensure_ready(enhancer=bool(enhancer))
                if not ok:
                    res["error"] = why
                    return res
                os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
                ext_s = os.path.splitext(src_img_path)[1].lower() or ".jpg"
                ext_d = os.path.splitext(target_path)[1].lower() or ".jpg"
                ext_o = os.path.splitext(out_path)[1].lower() or ".jpg"
                stamp = time.strftime("%H%M%S")
                n_src = "src_%s%s" % (stamp, ext_s)
                n_dst = "dst_%s%s" % (stamp, ext_d)
                self.progress_cb(0.12, "Загрузка фото на T4…")
                ok, why = self._upload(src_img_path, n_src)
                if not ok:
                    res["error"] = why
                    return res
                ok, why = self._upload(target_path, n_dst)
                if not ok:
                    res["error"] = why
                    return res
                job = {
                    "mode": "photo", "src": "work/" + n_src, "dst": "work/" + n_dst,
                    "out": "out/photo_%s%s" % (stamp, ext_o),
                    "which": which, "det_size": 640, "face_index": int(face_index),
                    "enhancer": bool(enhancer),
                }
                lk = self._look_dict(look)
                if lk:
                    job["look"] = lk
                r = self._run_job(job, out_path, timeout=timeout, start_progress=0.16)
                if not r.get("ok"):
                    res["error"] = str(r.get("error") or "ошибка T4")
                    res["cancelled"] = bool(r.get("cancelled"))
                    res["elapsed_s"] = time.time() - t0
                    return res
                res.update(
                    ok=True, elapsed_s=time.time() - t0,
                    providers=", ".join(r.get("providers") or []) if isinstance(r.get("providers"), list)
                    else str(r.get("providers") or ""),
                    message=str(r.get("message") or ""),
                    faces_swapped=int(r.get("faces_swapped", 0) or 0),
                )
                self.progress_cb(1.0, "Готово за %.1f с" % res["elapsed_s"])
                return res
            except Exception as exc:  # noqa: BLE001
                res["error"] = "%s: %s" % (type(exc).__name__, exc)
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
        timeout: float = 3600.0,
        look=None,
    ) -> Dict[str, object]:
        t0 = time.time()
        self.progress_cb = progress_cb or self.progress_cb
        self.cancel_event = cancel_event
        res: Dict[str, object] = {"ok": False, "output_path": out_video, "backend": "shared",
                                  "error": "", "elapsed_s": 0.0, "providers": "", "fps": 0.0}
        with self._busy:
            try:
                ok, why = self.ensure_ready(enhancer=bool(enhancer))
                if not ok:
                    res["error"] = why
                    return res
                os.makedirs(os.path.dirname(os.path.abspath(out_video)), exist_ok=True)
                ext_s = os.path.splitext(src_img_path)[1].lower() or ".jpg"
                ext_v = os.path.splitext(target_video)[1].lower() or ".mp4"
                stamp = time.strftime("%H%M%S")
                n_src = "src_%s%s" % (stamp, ext_s)
                n_vid = "target_%s%s" % (stamp, ext_v)
                self.progress_cb(0.10, "Загрузка видео на T4 (%d МБ)…" % max(1, os.path.getsize(target_video) // (1 << 20)))
                ok, why = self._upload(src_img_path, n_src)
                if not ok:
                    res["error"] = why
                    return res
                ok, why = self._upload(target_video, n_vid)
                if not ok:
                    res["error"] = why
                    return res
                job = {
                    "mode": "video", "src": "work/" + n_src, "target": "work/" + n_vid,
                    "out": "out/video_%s.mp4" % stamp,
                    "which": which, "det_size": 640, "detect_every": int(detect_every),
                    "face_index": int(face_index), "enhancer": bool(enhancer),
                }
                lk = self._look_dict(look)
                if lk:
                    job["look"] = lk
                r = self._run_job(job, out_video, timeout=timeout, start_progress=0.14)
                if not r.get("ok"):
                    res["error"] = str(r.get("error") or "ошибка T4")
                    res["cancelled"] = bool(r.get("cancelled"))
                    res["elapsed_s"] = time.time() - t0
                    return res
                res.update(
                    ok=True, elapsed_s=time.time() - t0,
                    providers=", ".join(r.get("providers") or []) if isinstance(r.get("providers"), list)
                    else str(r.get("providers") or ""),
                    message=str(r.get("message") or ""),
                    frames=int(r.get("frames", 0) or 0),
                    fps=float(r.get("fps", 0.0) or 0.0),
                )
                self.progress_cb(1.0, "Готово за %.1f с" % res["elapsed_s"])
                return res
            except Exception as exc:  # noqa: BLE001
                res["error"] = "%s: %s" % (type(exc).__name__, exc)
                res["elapsed_s"] = time.time() - t0
                return res

    def stop(self) -> None:
        """Do NOT stop the shared T4: RVC voice may still be using it."""
        self.log("Общий T4 не останавливаю — им пользуется голосовой ченджер.")
        self._ready = False
        self._fs_ready = False


def current_backend_status(account: Optional[int] = None) -> Dict[str, object]:
    return SharedColabBackend(account=account).status()
