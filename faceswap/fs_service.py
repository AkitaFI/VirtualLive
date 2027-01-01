# -*- coding: utf-8 -*-
"""Face-swap HTTP service (shared Colab T4 runtime).

Runs NEXT TO the RVC voice server (``server_streaming.py``) in the same Colab
T4 runtime and the same SSH tunnel.  The RVC server auto-detects this service
on 127.0.0.1:8766 and proxies ``/fs/*`` to it, so one T4 and one tunnel serve
both the voice changer and VirtualLive face swap.

Endpoints (all JSON unless noted)
---------------------------------
GET  /health                 -> {"ok","service","installed","loaded","loading",
                                 "ready","error","providers","models","rvc",
                                 "jobs","jobs_total","uptime_sec"}
POST /load       {"enhancer":bool}                -> {"ok","loading"}
POST /upload?name=<safe>   raw body               -> {"ok","path":"work/<name>","size"}
POST /job        {"mode":"photo"|"video","src":"work/a.jpg",
                  "dst":"work/b.jpg"|"target":"work/c.mp4","out":"out/x.jpg",
                  "which":"largest"|"all","det_size":640,"face_index":0,
                  "enhancer":false,"detect_every":2,"look":{...}} -> {"ok","id"}
GET  /job?id=...             -> {"ok","id","state":"queued"|"running"|"done"|
                                 "error"|"cancelled","progress":0..1,"message",
                                 "result":{...},"error":""}
POST /cancel?id=...          -> {"ok"}
GET  /download?name=out/x.jpg -> bytes (the result file)
POST /unload                 -> {"ok"}  (free GPU memory)

Models are looked for under ``--models``:
  inswapper_128.onnx, buffalo_l/{det_10g,w600k_r50,2d106det}.onnx,
  gfpgan-1024.onnx (only when the enhancer is used).
Missing files are pulled from the PC static server ``--pc-base`` (19000) on
demand.  `--pc-base ""` disables pulling (local tests).
"""
from __future__ import annotations

import argparse
import gc
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import cv2
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

# Models dir default: VL_FS_MODELS (installer) -> FS_MODELS -> faceswap/models.
_DEFAULT_MODELS = (
    (os.environ.get("VL_FS_MODELS") or "").strip()
    or (os.environ.get("FS_MODELS") or "").strip()
    or os.path.join(HERE, "models")
)

# Hide console windows for helper processes on Windows (no-op elsewhere).
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _subprocess_kwargs() -> dict:
    kw: dict = {}
    if _NO_WINDOW:
        kw["creationflags"] = _NO_WINDOW
    return kw

VERSION = "1.0"
SWAPPER_FILE = "inswapper_128.onnx"
SWAPPER_SIZE = 554253681
BUFFALO_FILE = "buffalo_l.zip"
BUFFALO_SIZE = 288621354
BUFFALO_NEEDED = ("det_10g.onnx", "w600k_r50.onnx", "2d106det.onnx")
GFPGAN_FILE = "gfpgan-1024.onnx"
GFPGAN_SIZE = 365875079
DET_THRESHOLDS = (0.5, 0.3, 0.2)

_SENSITIVE = re.compile(r"[^A-Za-z0-9._-]+")


def _log(msg: str) -> None:
    print("[%s] [fs_service] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


class Cancelled(Exception):
    pass


def _pick_providers():
    """Pick execution providers for the service host OS; returns (list, names).

    Windows: CUDA -> DirectML -> CPU (local CUDA if onnxruntime-gpu is present;
             on the Colab T4 runtime only CUDA is available, so it wins).
    macOS:   CoreML -> CPU (best effort; CoreML needs onnxruntime >= 1.16 with
             the CoreML EP in the macOS wheel).
    Linux:   CUDA -> CPU.
    """
    names = []
    try:
        import onnxruntime as ort
        if hasattr(ort, "preload_dlls"):
            try:
                ort.preload_dlls()
            except Exception:
                pass
        names = list(ort.get_available_providers())
    except Exception:
        names = []
    if "CUDAExecutionProvider" in names:
        return ["CUDAExecutionProvider", "CPUExecutionProvider"], names
    if sys.platform == "darwin":
        if "CoreMLExecutionProvider" in names:
            return ["CoreMLExecutionProvider", "CPUExecutionProvider"], names
        return ["CPUExecutionProvider"], names
    if "DmlExecutionProvider" in names:
        return [("DmlExecutionProvider", {}), "CPUExecutionProvider"], names
    return ["CPUExecutionProvider"], names


def _prov_names(providers):
    out = []
    for p in providers or []:
        out.append(p[0] if isinstance(p, (tuple, list)) else str(p))
    return out


def _find_ffmpeg():
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and os.path.isfile(exe):
            return exe
    except Exception:
        pass
    return shutil.which("ffmpeg") or None


def _imread(path: str):
    try:
        data = np.fromfile(path, dtype=np.uint8)
        if data.size == 0:
            return None
        return cv2.imdecode(data, cv2.IMREAD_COLOR)
    except Exception:
        return None


def _imwrite(path: str, img, quality: int = 95) -> bool:
    try:
        ext = os.path.splitext(path)[1].lower() or ".jpg"
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        params = []
        if ext in (".jpg", ".jpeg"):
            params = [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)]
        elif ext == ".png":
            params = [int(cv2.IMWRITE_PNG_COMPRESSION), 4]
        elif ext == ".webp":
            params = [int(cv2.IMWRITE_WEBP_QUALITY), int(quality)]
        ok, buf = cv2.imencode(ext, img, params)
        if not ok:
            return False
        buf.tofile(path)
        return os.path.isfile(path) and os.path.getsize(path) > 0
    except Exception:
        return False


def _mux_video(silent_video: str, original_video: str, out_path: str) -> bool:
    """Re-encode the silent swapped video to H.264 and keep the original audio."""
    ffmpeg = _find_ffmpeg()
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    if ffmpeg:
        base = [
            ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
            "-i", silent_video, "-i", original_video,
            "-map", "0:v:0", "-map", "1:a?",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "160k",
            "-movflags", "+faststart", "-shortest", out_path,
        ]
        try:
            r = subprocess.run(base, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               timeout=1800, **_subprocess_kwargs())
            if r.returncode == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 1024:
                return True
        except Exception:
            pass
        try:
            r = subprocess.run([
                ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
                "-i", silent_video,
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                "-pix_fmt", "yuv420p", "-movflags", "+faststart", out_path,
            ], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=1800,
                **_subprocess_kwargs())
            if r.returncode == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 1024:
                return True
        except Exception:
            pass
        _log("ffmpeg mux failed; keeping mp4v stream")
    try:
        shutil.copyfile(silent_video, out_path)
        return True
    except Exception:
        return False


class Service:
    def __init__(self, args) -> None:
        self.args = args
        self.host = args.host
        self.port = int(args.port)
        self.root = os.path.abspath(args.root)
        self.models_dir = os.path.abspath(args.models)
        self.pc_base = (args.pc_base or "").rstrip("/")
        self.rvc_health_url = (args.rvc_health or "").strip()
        self.work_dir = os.path.join(self.root, "work")
        self.out_dir = os.path.join(self.root, "out")
        for d in (self.root, self.work_dir, self.out_dir, self.models_dir):
            os.makedirs(d, exist_ok=True)
        self.started = time.time()

        self._lock = threading.RLock()
        self._load_lock = threading.Lock()
        self._load_thread = None
        self.providers, self.available = _pick_providers()
        self.provider_names = _prov_names(self.providers)
        self.app = None
        self.swapper = None
        self.enhancer = None
        self.installed = False
        self.loaded = False
        self.loading = False
        self.error = ""
        self.enhancer_loaded = False
        self.enhancer_failed = False
        self._load_enhancer_wanted = False
        self._dlc_bridge = None  # lazy: dlc_bridge module, False = unavailable

        self._jobs = {}
        self._jobs_order = []
        self._jobs_total = 0
        self._jobs_lock = threading.Lock()
        self._job_seq = 0
        self._q: "queue.Queue[str]" = queue.Queue()
        self._worker = threading.Thread(target=self._worker_loop, name="fs-job-worker", daemon=True)
        self._worker.start()

        self._rvc_cache = {"ts": 0.0, "val": None}
        self._rvc_lock = threading.Lock()
        _log("service starting: root=%s models=%s providers=%s (available=%s)" % (
            self.root, self.models_dir, self.provider_names, self.available))

    # -- models / loading ----------------------------------------------------
    def models_state(self) -> dict:
        bdir = self._buffalo_dir()
        return {
            SWAPPER_FILE: os.path.isfile(os.path.join(self.models_dir, SWAPPER_FILE)),
            "buffalo_l": all(os.path.isfile(os.path.join(bdir, f)) for f in BUFFALO_NEEDED),
            GFPGAN_FILE: os.path.isfile(os.path.join(self.models_dir, GFPGAN_FILE)),
        }

    def _buffalo_dir(self) -> str:
        """Dir holding buffalo_l onnx files (flat or legacy insightface layout)."""
        cands = [
            os.path.join(self.models_dir, "buffalo_l"),
            os.path.join(self.models_dir, "insightface", "models", "buffalo_l"),
        ]
        for c in cands:
            if all(os.path.isfile(os.path.join(c, f)) for f in BUFFALO_NEEDED):
                return c
        return cands[0]

    def _pull(self, rel: str, dst: str, want: int, timeout: int = 900) -> bool:
        if not self.pc_base:
            return False
        if os.path.isfile(dst) and (want <= 0 or os.path.getsize(dst) == want):
            return True
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        tmp = dst + ".part"
        # Try a few URL layouts: /faceswap/models/x, /models/x, /x
        rels = [rel]
        base_name = os.path.basename(rel)
        for alt in ("faceswap/models/" + base_name, "models/" + base_name, base_name):
            if alt not in rels:
                rels.append(alt)
        for attempt in range(1, 4):
            for r in rels:
                url = self.pc_base + "/" + "/".join(urllib.parse.quote(p) for p in r.split("/"))
                try:
                    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                    with urllib.request.urlopen(req, timeout=timeout) as resp, open(tmp, "wb") as f:
                        while True:
                            b = resp.read(1 << 20)
                            if not b:
                                break
                            f.write(b)
                    sz = os.path.getsize(tmp)
                    if want > 0 and sz != want:
                        raise IOError("size %d != %d" % (sz, want))
                    os.replace(tmp, dst)
                    _log("pulled %s (%d bytes) from %s" % (base_name, sz, url))
                    return True
                except Exception as exc:  # noqa: BLE001
                    _log("pull %s failed (attempt %d): %r" % (url, attempt, exc))
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
            time.sleep(1.5)
        return False

    def _ensure_models(self, need_enhancer: bool) -> None:
        st = self.models_state()
        if not st[SWAPPER_FILE]:
            if not self._pull("faceswap/models/" + SWAPPER_FILE,
                              os.path.join(self.models_dir, SWAPPER_FILE), SWAPPER_SIZE):
                raise RuntimeError("модель inswapper_128.onnx не найдена и не скачалась")
        if not st["buffalo_l"]:
            bdir = os.path.join(self.models_dir, "buffalo_l")
            legacy = os.path.join(self.models_dir, "insightface", "models", "buffalo_l")
            if all(os.path.isfile(os.path.join(legacy, f)) for f in BUFFALO_NEEDED):
                bdir = legacy
            if not all(os.path.isfile(os.path.join(bdir, f)) for f in BUFFALO_NEEDED):
                z = os.path.join(self.work_dir, BUFFALO_FILE)
                if not self._pull("faceswap/models/" + BUFFALO_FILE, z, BUFFALO_SIZE):
                    raise RuntimeError("модели buffalo_l не найдены и не скачались")
                try:
                    import zipfile
                    os.makedirs(bdir, exist_ok=True)
                    with zipfile.ZipFile(z) as zf:
                        zf.extractall(bdir)
                    if not os.path.isfile(os.path.join(bdir, "det_10g.onnx")):
                        for name in os.listdir(bdir):
                            sub = os.path.join(bdir, name)
                            if os.path.isdir(sub) and os.path.isfile(os.path.join(sub, "det_10g.onnx")):
                                for fn in os.listdir(sub):
                                    shutil.move(os.path.join(sub, fn), os.path.join(bdir, fn))
                                shutil.rmtree(sub, ignore_errors=True)
                                break
                    if not os.path.isfile(os.path.join(bdir, "det_10g.onnx")):
                        raise RuntimeError("в архиве buffalo_l нет det_10g.onnx")
                except Exception as exc:  # noqa: BLE001
                    raise RuntimeError("не удалось распаковать buffalo_l: %r" % (exc,))
        if need_enhancer and not os.path.isfile(os.path.join(self.models_dir, GFPGAN_FILE)):
            self._pull("faceswap/models/" + GFPGAN_FILE,
                       os.path.join(self.models_dir, GFPGAN_FILE), GFPGAN_SIZE)

    def _ensure_insightface(self) -> None:
        try:
            import insightface  # noqa: F401
            return
        except Exception:
            pass
        _log("insightface not installed - pip install (a few seconds on T4)…")
        try:
            r = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "insightface"],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=600,
                               **_subprocess_kwargs())
            _log("pip insightface rc=%s" % r.returncode)
            if r.returncode != 0:
                raise RuntimeError("pip install insightface failed: " +
                                   (r.stdout or b"").decode("utf-8", "replace")[-300:])
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError("insightface не установлен: %r" % (exc,))

    def _ensure_dlc_deps(self) -> None:
        """Install the extra Python packages the vendored DLC modules import.

        DLC needs certifi + tqdm (small, pure Python).  cv2/numpy/onnxruntime/
        insightface are already required by the service; ffmpeg comes from
        imageio-ffmpeg (or system ffmpeg) and is checked separately.
        """
        missing = []
        import importlib.util
        for mod, pkg in (("certifi", "certifi"), ("tqdm", "tqdm")):
            if importlib.util.find_spec(mod) is None:
                missing.append(pkg)
        if not missing:
            return
        _log("DLC deps missing (%s) - pip install…" % ", ".join(missing))
        try:
            r = subprocess.run([sys.executable, "-m", "pip", "install", "-q", *missing],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=300,
                               **_subprocess_kwargs())
            _log("pip DLC deps rc=%s" % r.returncode)
        except Exception as exc:  # noqa: BLE001
            _log("pip DLC deps failed: %r" % (exc,))

    def _load_sync(self, need_enhancer: bool = False) -> tuple[bool, str]:
        with self._load_lock:
            if self.loaded:
                if need_enhancer and not self.enhancer_loaded:
                    self._load_enhancer()
                    if not self.enhancer_loaded:
                        return True, "loaded without enhancer"
                return True, "ready"
            self.loading = True
            self.error = ""
            t0 = time.time()
            try:
                self._ensure_insightface()
                self._ensure_dlc_deps()
                self.installed = True
                self._ensure_models(need_enhancer)
                import insightface
                from insightface.app import FaceAnalysis
                bdir = self._buffalo_dir()
                if not os.path.isdir(bdir):
                    raise RuntimeError("buffalo_l dir missing: %s" % bdir)
                swapper_path = os.path.join(self.models_dir, SWAPPER_FILE)
                _log("loading models with %s…" % self.provider_names)
                app = FaceAnalysis(
                    name=bdir,
                    providers=self.providers,
                    allowed_modules=["detection", "recognition", "landmark_2d_106"],
                )
                app.prepare(ctx_id=0, det_size=(640, 640), det_thresh=0.5)
                swapper = insightface.model_zoo.get_model(swapper_path, providers=self.providers)
                if swapper is None:
                    raise RuntimeError("inswapper model could not be loaded")
                self.app = app
                self.swapper = swapper
                self.loaded = True
                self._dlc_bridge = None  # re-init the DLC bridge with the loaded models
                # Initialise the real Deep-Live-Cam pipeline (when the bundle is
                # present) so /health can report it; failures degrade to legacy.
                try:
                    bridge = self._dlc()
                    if bridge is not None:
                        _log("DLC pipeline ready (vendored Deep-Live-Cam)")
                    else:
                        _log("DLC pipeline unavailable; legacy dlc_look will be used")
                except Exception as exc:  # noqa: BLE001
                    _log("DLC init failed: %r" % (exc,))
                if need_enhancer:
                    self._load_enhancer()
                self.loading = False
                _log("models loaded in %.1fs (providers=%s)" % (time.time() - t0, self.provider_names))
                return True, "ready"
            except Exception as exc:  # noqa: BLE001
                self.loading = False
                self.error = "%s: %s" % (type(exc).__name__, exc)
                _log("load failed: %s\n%s" % (self.error, traceback.format_exc()[-1200:]))
                return False, self.error

    def _load_enhancer(self) -> bool:
        if self.enhancer_loaded:
            return True
        if self.enhancer_failed:
            return False
        path = os.path.join(self.models_dir, GFPGAN_FILE)
        if not os.path.isfile(path):
            self._pull("faceswap/models/" + GFPGAN_FILE, path, GFPGAN_SIZE)
        if not os.path.isfile(path):
            _log("gfpgan-1024.onnx not available; enhancer disabled")
            self.enhancer_failed = True
            return False
        try:
            from blending import FaceEnhancer
            self.enhancer = FaceEnhancer(path, providers=self.providers, log=_log)
            self.enhancer_loaded = True
            _log("GFPGAN enhancer loaded")
            return True
        except Exception as exc:  # noqa: BLE001
            self.enhancer_failed = True
            _log("GFPGAN load failed: %r" % (exc,))
            return False

    def start_load(self, need_enhancer: bool = False) -> None:
        self._load_enhancer_wanted = self._load_enhancer_wanted or bool(need_enhancer)
        if self.loaded and not need_enhancer:
            return
        if self.loading:
            return
        with self._lock:
            if self.loading:
                return
            self.loading = True
        t = threading.Thread(target=self._load_background, args=(need_enhancer,), name="fs-loader", daemon=True)
        self._load_thread = t
        t.start()

    def _load_background(self, need_enhancer: bool) -> None:
        ok, why = self._load_sync(need_enhancer)
        if not ok:
            with self._lock:
                self.loading = False
                self.error = why

    def ensure_loaded(self, need_enhancer: bool = False) -> tuple[bool, str]:
        if self.loaded and (not need_enhancer or self.enhancer_loaded or self.enhancer_failed):
            return True, "ready"
        if self.loading and self._load_thread is not None and self._load_thread.is_alive():
            self._load_thread.join(timeout=900)
            if self.loaded:
                if need_enhancer and not self.enhancer_loaded:
                    self._load_enhancer()
                return True, "ready"
            return False, self.error or "модели не загрузились"
        return self._load_sync(need_enhancer)

    def unload(self) -> None:
        with self._lock:
            self.app = None
            self.swapper = None
            self.enhancer = None
            self.loaded = False
            self.enhancer_loaded = False
            self.enhancer_failed = False
            self.error = ""
        gc.collect()
        try:
            import onnxruntime as ort
            ort.cuda.empty_cache()  # type: ignore[attr-defined]
        except Exception:
            pass

    # -- RVC probe -----------------------------------------------------------
    def rvc_status(self):
        if not self.rvc_health_url:
            return None
        now = time.time()
        with self._rvc_lock:
            if now - self._rvc_cache["ts"] < 2.0 and self._rvc_cache["val"] is not None:
                return self._rvc_cache["val"]
        val = {"ready": False, "voice": ""}
        try:
            req = urllib.request.Request(self.rvc_health_url, headers={"Connection": "close"})
            with urllib.request.urlopen(req, timeout=0.7) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
            val = {"ready": bool(data.get("ready")), "voice": str(data.get("voice") or ""),
                   "providers": data.get("providers") or []}
        except Exception as exc:  # noqa: BLE001
            val = {"ready": False, "voice": "", "error": type(exc).__name__}
        with self._rvc_lock:
            self._rvc_cache = {"ts": now, "val": val}
        return val

    # -- paths / job store ---------------------------------------------------
    def resolve(self, rel: str, must_exist: bool = False) -> str:
        if not rel:
            raise ValueError("пустой путь")
        rel = str(rel).replace("\\", "/").strip()
        if rel.startswith("/"):
            rel = rel.lstrip("/")
        parts = [p for p in rel.split("/") if p not in ("", ".")]
        if any(p == ".." for p in parts):
            raise ValueError("недопустимый путь: %s" % rel)
        full = os.path.abspath(os.path.join(self.root, *parts))
        root = os.path.abspath(self.root)
        if not (full == root or full.startswith(root + os.sep)):
            raise ValueError("путь вне рабочей папки: %s" % rel)
        if must_exist and not os.path.isfile(full):
            raise FileNotFoundError("файл не найден: %s" % rel)
        return full

    def _job_view(self, j: dict) -> dict:
        return {k: v for k, v in j.items() if k != "cancel"}

    def job_view(self, jid: str):
        with self._jobs_lock:
            j = self._jobs.get(jid)
            if j is None:
                return None
            view = self._job_view(j)
            view["ts"] = j.get("finished") or j.get("started") or j.get("created") or time.time()
            return view

    def active_jobs(self) -> int:
        with self._jobs_lock:
            return sum(1 for j in self._jobs.values() if j["state"] in ("queued", "running"))

    def submit(self, job: dict) -> str:
        with self._jobs_lock:
            self._job_seq += 1
            jid = "j%03d_%s" % (self._job_seq, time.strftime("%H%M%S"))
            rec = {
                "id": jid, "state": "queued", "mode": job.get("mode", "photo"),
                "progress": 0.0, "message": "В очереди", "error": "",
                "created": time.time(), "started": 0.0, "finished": 0.0,
                "result": None, "cancel": threading.Event(), "job": job,
            }
            self._jobs[jid] = rec
            self._jobs_order.append(jid)
            self._jobs_total += 1
            # keep the list bounded
            while len(self._jobs_order) > 80:
                old = self._jobs_order.pop(0)
                o = self._jobs.get(old)
                if o and o["state"] in ("queued", "running"):
                    self._jobs_order.append(old)
                    break
                self._jobs.pop(old, None)
        self._q.put(jid)
        return jid

    def cancel(self, jid: str) -> bool:
        with self._jobs_lock:
            j = self._jobs.get(jid)
            if j is None:
                return False
            j["cancel"].set()
            if j["state"] == "queued":
                j["state"] = "cancelled"
                j["error"] = "Отменено"
                j["finished"] = time.time()
            return True

    # -- detection / swap helpers -------------------------------------------
    def _detect(self, img, thresh=DET_THRESHOLDS):
        app = self.app
        faces = []
        old = getattr(app.det_model, "det_thresh", 0.5)
        try:
            for th in thresh:
                try:
                    app.det_model.det_thresh = float(th)
                except Exception:
                    pass
                faces = app.get(img)
                if faces:
                    break
        finally:
            try:
                app.det_model.det_thresh = old
            except Exception:
                pass
        faces = list(faces or [])
        faces.sort(key=lambda f: (float(f.bbox[2]) - float(f.bbox[0])) *
                                (float(f.bbox[3]) - float(f.bbox[1])), reverse=True)
        return faces

    def _look(self, job: dict):
        from dlc_look import LookOptions, to_look_options, look_needs_landmarks
        raw = job.get("look")
        if raw is None:
            opts = LookOptions()
        else:
            opts = to_look_options(raw)
        # The service applies GFPGAN itself (job.enhancer) after the swap; never
        # let dlc_look load a second copy of the enhancer.
        if getattr(opts, "enhance", False):
            job["enhancer"] = True
            opts.enhance = False
        return opts, look_needs_landmarks(opts)

    def _dlc(self):
        """The vendored Deep-Live-Cam bridge, or None when unavailable.

        The bridge shares the service's already-loaded FaceAnalysis + inswapper
        so the DLC pipeline does not load a second copy of the models on T4.
        """
        if getattr(self, "_dlc_bridge", None) is not None:
            return self._dlc_bridge
        try:
            import dlc_bridge
        except Exception as exc:  # noqa: BLE001 - legacy fallback is valid
            _log("dlc_bridge unavailable (%r); using legacy dlc_look" % (exc,))
            self._dlc_bridge = False
            return None
        try:
            dlc_bridge.configure(
                providers=self.providers,
                models_dir=self.models_dir,
                det_size=640,
                temp_root=self.work_dir,
                log=_log,
            )
            if self.app is not None and self.swapper is not None:
                dlc_bridge.share_resources(self.app, self.swapper)
            self._dlc_bridge = dlc_bridge
            return dlc_bridge
        except Exception as exc:  # noqa: BLE001
            _log("dlc_bridge configure failed (%r); using legacy dlc_look" % (exc,))
            self._dlc_bridge = False
            return None

    def _dlc_for(self, look):
        """(bridge, use_dlc) for this job's look options."""
        if not self._dlc_use(look):
            return None, False
        bridge = self._dlc()
        return bridge, bridge is not None

    @staticmethod
    def _dlc_use(look) -> bool:
        try:
            import dlc_bridge
            return bool(dlc_bridge.is_dlc_look(look))
        except Exception:
            return False

    def _dlc_enhance(self, out, faces):
        """GFPGAN via the DLC enhancer (falls back to legacy FaceEnhancer)."""
        bridge = self._dlc()
        if bridge is not None and bridge.enhance_face is not None:
            try:
                return bridge.enhance_face(out, faces)
            except Exception as exc:  # noqa: BLE001
                _log("DLC enhancer failed: %r" % (exc,))
        return self._apply_enhancer(out, faces)

    def _attach_landmarks(self, img, faces, look) -> None:
        if not faces:
            return
        try:
            from dlc_look import ensure_landmarks
            ensure_landmarks(self.app, img, faces)
        except Exception as exc:  # noqa: BLE001
            _log("landmarks unavailable: %r" % (exc,))

    def _apply_enhancer(self, out, faces):
        if not faces:
            return out
        if not self.enhancer_loaded:
            self._load_enhancer()
        if not self.enhanced_ready():
            return out
        try:
            return self.enhancer.enhance_frame(out, faces)
        except Exception as exc:  # noqa: BLE001
            _log("enhancer failed: %r" % (exc,))
            return out

    def enhanced_ready(self) -> bool:
        return bool(self.enhancer is not None and self.enhancer_loaded)

    # -- job execution -------------------------------------------------------
    def _worker_loop(self) -> None:
        while True:
            jid = self._q.get()
            with self._jobs_lock:
                rec = self._jobs.get(jid)
                if rec is None or rec["state"] == "cancelled":
                    continue
                rec["state"] = "running"
                rec["started"] = time.time()
                rec["message"] = "Загрузка моделей…"
            try:
                job = rec["job"]
                mode = str(job.get("mode") or "photo").lower()
                want_enh = bool(job.get("enhancer"))
                if isinstance(job.get("look"), dict):
                    want_enh = want_enh or bool(job["look"].get("enhance"))
                ok, why = self.ensure_loaded(need_enhancer=want_enh)
                if not ok:
                    raise RuntimeError(why or "модели не загрузились")
                if mode == "video":
                    result = self.run_video(rec, job)
                else:
                    result = self.run_photo(rec, job)
                with self._jobs_lock:
                    rec["state"] = "done"
                    rec["progress"] = 1.0
                    rec["result"] = result
                    rec["message"] = str(result.get("message") or "Готово")
                    rec["finished"] = time.time()
            except Cancelled:
                with self._jobs_lock:
                    rec["state"] = "cancelled"
                    rec["error"] = "Отменено"
                    rec["finished"] = time.time()
            except Exception as exc:  # noqa: BLE001
                _log("job %s failed: %s\n%s" % (jid, exc, traceback.format_exc()[-1500:]))
                with self._jobs_lock:
                    rec["state"] = "error"
                    rec["error"] = "%s: %s" % (type(exc).__name__, exc)
                    rec["finished"] = time.time()

    def _check(self, rec) -> None:
        if rec["cancel"].is_set():
            raise Cancelled()

    def _set_progress(self, rec, p: float, msg: str = "") -> None:
        with self._jobs_lock:
            rec["progress"] = max(0.0, min(1.0, float(p)))
            if msg:
                rec["message"] = msg

    def _out_rel(self, out_full: str) -> str:
        rel = os.path.relpath(out_full, self.root).replace("\\", "/")
        return rel

    def _src_targets(self, job: dict):
        src_path = self.resolve(str(job.get("src") or ""), must_exist=True)
        src_img = _imread(src_path)
        if src_img is None:
            raise RuntimeError("не удалось прочитать фото-источник")
        faces = self._detect(src_img)
        if not faces:
            raise RuntimeError("на фото-источнике не найдено лицо")
        idx = max(0, min(int(job.get("face_index") or 0), len(faces) - 1))
        return faces[idx], src_img

    def run_photo(self, rec: dict, job: dict) -> dict:
        from dlc_look import swap_with_look, paste_with_look
        t0 = time.time()
        self._check(rec)
        self._set_progress(rec, 0.05, "Определяю лица…")
        source_face, _src_img = self._src_targets(job)
        dst_path = self.resolve(str(job.get("dst") or ""), must_exist=True)
        dst_img = _imread(dst_path)
        if dst_img is None:
            raise RuntimeError("не удалось прочитать целевое фото")
        faces = self._detect(dst_img)
        if not faces:
            raise RuntimeError("на целевом фото не найдено лицо")
        which = str(job.get("which") or "largest").lower()
        targets = faces if which == "all" else [faces[0]]
        look, needs_lm = self._look(job)
        bridge, use_dlc = self._dlc_for(look)
        out = dst_img
        if use_dlc:
            # Real Deep-Live-Cam pipeline: DLC swap + paste-back (+ GFPGAN).
            self._set_progress(rec, 0.30, "Замена лиц (DLC-пайплайн)…")
            self._check(rec)
            try:
                out = bridge.swap_faces(
                    dst_img, source_face, targets, look,
                    enhancer=False,
                )
            except Exception as exc:  # noqa: BLE001
                _log("DLC photo failed (%r); falling back to legacy dlc_look" % (exc,))
                use_dlc = False
        if not use_dlc:
            if needs_lm:
                self._attach_landmarks(dst_img, targets, look)
            self._check(rec)
            original = dst_img.copy() if len(targets) > 1 else dst_img
            for i, f in enumerate(targets):
                self._check(rec)
                out = swap_with_look(out, self.swapper, source_face, f, look,
                                     original_frame=original)
                self._set_progress(rec, 0.15 + 0.65 * (i + 1) / max(1, len(targets)),
                                   "Замена лица %d/%d…" % (i + 1, len(targets)))
        if bool(job.get("enhancer")):
            self._set_progress(rec, 0.85, "Улучшение лица (GFPGAN)…")
            if use_dlc and bridge is not None:
                out = self._dlc_enhance(out, targets)
            else:
                out = self._apply_enhancer(out, targets)
        out_rel = str(job.get("out") or "")
        if not out_rel:
            out_rel = "out/photo_%s.jpg" % time.strftime("%H%M%S")
        out_path = self.resolve(out_rel)
        if not out_path.startswith(self.out_dir + os.sep):
            out_path = os.path.join(self.out_dir, os.path.basename(out_path))
        if not _imwrite(out_path, out):
            raise RuntimeError("не удалось сохранить результат")
        elapsed = time.time() - t0
        return {
            "ok": True, "error": "", "output": self._out_rel(out_path), "out": self._out_rel(out_path),
            "faces_swapped": len(targets), "elapsed_s": elapsed,
            "providers": self.provider_names, "frames": 1, "fps": 0.0,
            "message": "Готово: лиц заменено %d, %.1f с" % (len(targets), elapsed),
        }

    def run_video(self, rec: dict, job: dict) -> dict:
        from dlc_look import swap_with_look, temporal_blend
        t0 = time.time()
        self._check(rec)
        self._set_progress(rec, 0.04, "Определяю лица…")
        source_face, _src_img = self._src_targets(job)
        target_video = self.resolve(str(job.get("target") or job.get("dst") or ""), must_exist=True)
        out_rel = str(job.get("out") or "")
        if not out_rel:
            out_rel = "out/video_%s.mp4" % time.strftime("%H%M%S")
        out_path = self.resolve(out_rel)
        if not out_path.startswith(self.out_dir + os.sep):
            out_path = os.path.join(self.out_dir, os.path.basename(out_path))
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        silent_path = os.path.join(self.work_dir, "silent_%s.mp4" % time.strftime("%H%M%S"))
        which = str(job.get("which") or "largest").lower()
        detect_every = max(1, int(job.get("detect_every") or 2))
        long_side = int(job.get("det_size") or 640)
        look, needs_lm = self._look(job)
        bridge, use_dlc = self._dlc_for(look)
        if use_dlc:
            # Real Deep-Live-Cam pipeline: FFmpeg pipes, DLC per-frame
            # processing (interpolation, sharpness), audio mux.
            self._set_progress(rec, 0.10, "Обработка видео (DLC-пайплайн)…")
            work = os.path.join(self.work_dir, "dlc")
            try:
                ok_dlc, n_frames = bridge.swap_video(
                    str(job.get("src") or ""),
                    target_video, out_path, which=which, det_size=long_side,
                    face_index=int(job.get("face_index") or 0), look=look,
                    enhancer=bool(job.get("enhancer")),
                    providers=self.providers, models_dir=self.models_dir,
                    progress_cb=lambda p, m: self._set_progress(rec, p, m),
                    cancel_event=rec["cancel"], temp_root=work, log=_log,
                    source_face=source_face, app=self.app, swapper=self.swapper,
                )
            except Exception as exc:  # noqa: BLE001
                if type(exc).__name__ == "Cancelled":
                    raise Cancelled()
                _log("DLC video failed (%r); falling back to legacy pipeline" % (exc,))
                ok_dlc, n_frames = False, 0
            if ok_dlc and os.path.isfile(out_path) and os.path.getsize(out_path) > 1024:
                elapsed = time.time() - t0
                try:
                    os.remove(silent_path)
                except OSError:
                    pass
                return {
                    "ok": True, "error": "", "output": self._out_rel(out_path),
                    "out": self._out_rel(out_path),
                    "faces_swapped": n_frames, "frames": n_frames,
                    "fps": (n_frames / elapsed) if elapsed > 0 else 0.0,
                    "elapsed_s": elapsed, "providers": self.provider_names,
                    "message": "Готово: %d кадров за %.1f с (%.1f fps)" % (
                        n_frames, elapsed, n_frames / elapsed if elapsed > 0 else 0.0),
                }
            # DLC failed: fall through to the legacy frame loop.
            use_dlc = False
        cap = cv2.VideoCapture(target_video)
        if not cap.isOpened():
            raise RuntimeError("не удалось открыть видео")
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0) or 25.0
        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        writer = cv2.VideoWriter(silent_path, cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h))
        if not writer.isOpened():
            cap.release()
            raise RuntimeError("не удалось создать выходное видео")
        last_targets = []
        prev_out = None
        frames = 0
        swapped_frames = 0
        last_faces = []
        try:
            while True:
                self._check(rec)
                ok, frame = cap.read()
                if not ok or frame is None:
                    break
                if frames % detect_every == 0:
                    faces = self._detect(frame)
                    last_faces = faces
                    if needs_lm:
                        self._attach_landmarks(frame, faces, look)
                    last_targets = faces if which == "all" else faces[:1]
                out = frame
                if last_targets:
                    original = frame.copy() if len(last_targets) > 1 else frame
                    for f in last_targets:
                        self._check(rec)
                        out = swap_with_look(out, self.swapper, source_face, f, look,
                                             original_frame=original)
                    if bool(job.get("enhancer")):
                        out = self._apply_enhancer(out, last_targets)
                    if look.interpolation:
                        out = temporal_blend(prev_out, out, look.interpolation_weight)
                        prev_out = out
                    swapped_frames += 1
                elif look.interpolation:
                    prev_out = None
                writer.write(out)
                frames += 1
                if total > 0 and (frames % 5 == 0 or frames == total):
                    p = min(0.95, 0.08 + 0.85 * frames / total)
                    el = time.time() - t0
                    self._set_progress(rec, p, "Обработка видео: %d/%d кадров (%.1f fps)…" % (
                        frames, total, frames / el if el > 0 else 0.0))
                elif total <= 0 and frames % 10 == 0:
                    el = time.time() - t0
                    self._set_progress(rec, 0.5, "Обработка видео: %d кадров (%.1f fps)…" % (
                        frames, frames / el if el > 0 else 0.0))
        finally:
            try:
                cap.release()
            except Exception:
                pass
            try:
                writer.release()
            except Exception:
                pass
        if frames == 0:
            raise RuntimeError("в видео не прочитано ни одного кадра")
        self._check(rec)
        self._set_progress(rec, 0.96, "Кодирование H.264 и добавление звука…")
        if not _mux_video(silent_path, target_video, out_path):
            raise RuntimeError("не удалось сохранить видео")
        try:
            os.remove(silent_path)
        except OSError:
            pass
        elapsed = time.time() - t0
        return {
            "ok": True, "error": "", "output": self._out_rel(out_path), "out": self._out_rel(out_path),
            "faces_swapped": swapped_frames, "frames": frames,
            "fps": (frames / elapsed) if elapsed > 0 else 0.0,
            "elapsed_s": elapsed, "providers": self.provider_names,
            "message": "Готово: %d кадров за %.1f с (%.1f fps)" % (frames, elapsed,
                                                               frames / elapsed if elapsed > 0 else 0.0),
        }

    # -- health --------------------------------------------------------------
    def health(self) -> dict:
        st = self.models_state()
        installed = bool(self.installed or self.loaded)
        if not installed:
            try:
                import importlib.util
                installed = importlib.util.find_spec("insightface") is not None
            except Exception:
                installed = False
        return {
            "ok": True,
            "service": "faceswap",
            "version": VERSION,
            "installed": installed,
            "loaded": bool(self.loaded),
            "loading": bool(self.loading),
            "ready": bool(self.loaded and not self.loading),
            "error": self.error or "",
            "providers": self.provider_names,
            "available_providers": self.available,
            "models": st,
            "model_paths": {
                SWAPPER_FILE: os.path.join(self.models_dir, SWAPPER_FILE),
                "buffalo_l": os.path.join(self.models_dir, "buffalo_l"),
                GFPGAN_FILE: os.path.join(self.models_dir, GFPGAN_FILE),
            },
            "enhancer_loaded": bool(self.enhancer_loaded),
            "dlc": bool(self._dlc() is not None),
            "pipeline": "dlc" if self._dlc() is not None else "legacy",
            "rvc": self.rvc_status(),
            "jobs": self.active_jobs(),
            "jobs_total": self._jobs_total,
            "uptime_sec": time.time() - self.started,
        }


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------
SERVICE: Service = None  # type: ignore[assignment]


def _json_reply(handler, obj: dict, status: int = 200) -> None:
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    try:
        handler.wfile.write(body)
    except Exception:
        pass


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "fs-service/" + VERSION

    def log_message(self, fmt, *args):  # noqa: A003
        pass

    def _body(self) -> bytes:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        return self.rfile.read(n) if n > 0 else b""

    def do_GET(self):  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        q = urllib.parse.parse_qs(parsed.query or "")
        if path in ("/health", "/"):
            _json_reply(self, SERVICE.health())
            return
        if path == "/job":
            jid = (q.get("id") or [""])[0]
            view = SERVICE.job_view(jid)
            if view is None:
                _json_reply(self, {"ok": False, "error": "job not found", "id": jid}, 404)
                return
            view["ok"] = True
            _json_reply(self, view)
            return
        if path == "/download":
            name = (q.get("name") or [""])[0]
            try:
                full = SERVICE.resolve(name)
                if not os.path.isfile(full) and os.path.isfile(os.path.join(SERVICE.out_dir, os.path.basename(name))):
                    full = os.path.join(SERVICE.out_dir, os.path.basename(name))
            except Exception as exc:  # noqa: BLE001
                _json_reply(self, {"ok": False, "error": str(exc)}, 400)
                return
            if not os.path.isfile(full):
                _json_reply(self, {"ok": False, "error": "file not found: %s" % name}, 404)
                return
            ext = os.path.splitext(full)[1].lower()
            ctype = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                     ".webp": "image/webp", ".mp4": "video/mp4", ".mov": "video/quicktime",
                     ".webm": "video/webm"}.get(ext, "application/octet-stream")
            size = os.path.getsize(full)
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            try:
                with open(full, "rb") as f:
                    while True:
                        chunk = f.read(1 << 20)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        _json_reply(self, {"ok": False, "error": "not found", "path": path}, 404)

    def do_POST(self):  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        q = urllib.parse.parse_qs(parsed.query or "")
        if path == "/load":
            raw = self._body()
            try:
                data = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:
                data = {}
            need_enh = bool(data.get("enhancer"))
            if SERVICE.loaded and need_enh and not SERVICE.enhancer_loaded and not SERVICE.enhancer_failed:
                threading.Thread(target=SERVICE._load_enhancer, name="fs-enh", daemon=True).start()
            elif not SERVICE.loaded:
                SERVICE.start_load(need_enh)
            _json_reply(self, {"ok": True, "loading": bool(SERVICE.loading or not SERVICE.loaded),
                               "enhancer": need_enh})
            return
        if path == "/unload":
            self._body()
            SERVICE.unload()
            _json_reply(self, {"ok": True})
            return
        if path == "/upload":
            name = (q.get("name") or [""])[0]
            base = _SENSITIVE.sub("_", os.path.basename(name)).strip("._") or ("up_%s" % time.strftime("%H%M%S"))
            dst = os.path.join(SERVICE.work_dir, base)
            tmp = dst + ".part"
            try:
                n = 0
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = 0
                with open(tmp, "wb") as f:
                    remaining = length
                    while remaining > 0:
                        chunk = self.rfile.read(min(1 << 20, remaining))
                        if not chunk:
                            break
                        f.write(chunk)
                        n += len(chunk)
                        remaining -= len(chunk)
                    if length <= 0:
                        # chunked / unknown length: read until EOF
                        while True:
                            chunk = self.rfile.read(1 << 20)
                            if not chunk:
                                break
                            f.write(chunk)
                            n += len(chunk)
                if n <= 0:
                    raise RuntimeError("пустое тело загрузки")
                os.replace(tmp, dst)
            except Exception as exc:  # noqa: BLE001
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                _json_reply(self, {"ok": False, "error": "upload: %r" % (exc,)}, 400)
                return
            _json_reply(self, {"ok": True, "path": "work/" + base, "name": base, "size": n})
            return
        if path == "/job":
            raw = self._body()
            try:
                job = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception as exc:  # noqa: BLE001
                _json_reply(self, {"ok": False, "error": "bad json: %r" % (exc,)}, 400)
                return
            mode = str(job.get("mode") or "photo").lower()
            if mode not in ("photo", "video"):
                _json_reply(self, {"ok": False, "error": "mode must be photo|video"}, 400)
                return
            try:
                if mode == "photo":
                    SERVICE.resolve(str(job.get("src") or ""), must_exist=True)
                    SERVICE.resolve(str(job.get("dst") or ""), must_exist=True)
                else:
                    SERVICE.resolve(str(job.get("src") or ""), must_exist=True)
                    SERVICE.resolve(str(job.get("target") or job.get("dst") or ""), must_exist=True)
            except Exception as exc:  # noqa: BLE001
                _json_reply(self, {"ok": False, "error": str(exc)}, 400)
                return
            jid = SERVICE.submit(job)
            _json_reply(self, {"ok": True, "id": jid})
            return
        if path == "/cancel":
            jid = (q.get("id") or [""])[0]
            ok = SERVICE.cancel(jid)
            _json_reply(self, {"ok": ok, "id": jid})
            return
        _json_reply(self, {"ok": False, "error": "not found", "path": path}, 404)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Face-swap HTTP service (shared Colab T4 runtime)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=int(os.environ.get("FS_PORT", "8766")))
    ap.add_argument("--root", default=os.environ.get("FS_ROOT", HERE))
    ap.add_argument("--models", default=_DEFAULT_MODELS,
                    help="faceswap models dir (default: VL_FS_MODELS / FS_MODELS / <here>/models)")
    ap.add_argument("--pc-base", default=os.environ.get("FS_PC_BASE", ""),
                    help="PC static server base URL (http://127.0.0.1:19000); '' disables pulling")
    ap.add_argument("--rvc-health", default=os.environ.get("FS_RVC_HEALTH", ""),
                    help="RVC server health URL to report in /health (optional)")
    ap.add_argument("--preload", action="store_true", help="start loading models at once")
    args = ap.parse_args(argv)
    global SERVICE
    SERVICE = Service(args)
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.daemon_threads = True
    _log("listening on http://%s:%d (root=%s)" % (args.host, args.port, SERVICE.root))
    if args.preload:
        SERVICE.start_load(False)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            httpd.server_close()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
