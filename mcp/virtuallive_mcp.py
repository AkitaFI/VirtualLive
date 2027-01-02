#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""VirtualLive MCP server (stdio, JSON-RPC 2.0, stdlib only).

Lets an AI assistant speak or convert audio through the user's installed RVC
voices (RVC v2 ONNX, 48 kHz) fully locally::

    TTS (Windows SAPI / macOS say / Linux espeak)  ->  RVC voice  ->  WAV/MP3

The server speaks the Model Context Protocol over stdin/stdout with
newline-delimited JSON-RPC messages (the standard MCP stdio framing).  All
diagnostics go to stderr; stdout is reserved for protocol traffic.

Tools:
    list_voices         installed RVC voices (id, name, default, base, epochs)
    voice_status        readiness: base models, voices, local RVC server, GPU,
                        TTS engines, in-process cached pipelines
    convert_audio       speech audio file -> RVC voice -> WAV/MP3
    speak               text -> TTS -> RVC voice -> WAV/MP3 (optional playback)
    set_default_voice   change the registry default voice
    stop_playback       stop a playback started by speak(play=true)

Engine:
    * Direct: imports ``voice/rvc_onnx.py`` (the same pipeline the app uses),
      loads the voice + base models once and caches the pipeline in-process.
      On Windows the DirectML provider is used when available
      (onnxruntime-directml), otherwise CPU.  Model load is slow (~6-20 s on a
      T600), so the first call takes longer than the rest.
    * Fallback: if direct loading/conversion fails (e.g. base models missing
      locally) and a local RVC streaming server is running on
      ``127.0.0.1:8765`` or ``127.0.0.1:8767`` (``voice/server_streaming.py``
      or ``voice/local_rvc_up.py``), the file is converted through its
      ``/convert`` endpoint in blocks.  Set ``VL_MCP_SERVER_URL`` to point at
      another server.

Environment (all optional):
    VL_ROOT               VirtualLive root (default: parent of mcp/)
    VL_VOICES_DIR         voices library (default <root>/voice/voices)
    VL_MODELS_DIR / VL_BASE_MODELS_DIR
                          base RVC models (default <root>/cloud-pack/voice)
    VL_MCP_OUT_DIR        where default outputs are written (<root>/cache/mcp)
    VL_MCP_ENGINE         auto | direct | server   (default auto)
    VL_MCP_PROVIDER       auto | dml | cuda | cpu  (default auto)
    VL_MCP_SERVER_URL     e.g. http://127.0.0.1:8765
    VL_MCP_MAX_TEXT       max speak text length in characters (default 3000)
    VL_MCP_MAX_AUDIO_SECONDS  max input duration (default 600)
    VL_MCP_TTS_VOICE      explicit TTS voice name/prefix (e.g. "Microsoft Irina")
    VL_MCP_TTS_RATE       default TTS rate -10..10 (default 0)
    VL_MCP_TTS_LANG       auto | ru | en  (default auto: Cyrillic vs Latin)
    VL_MCP_PLAY_DEVICE    sounddevice output device for play=true (default OS)
    VL_MCP_PLAY_GAIN      playback gain (default 0.9)
    VL_MCP_MAX_CACHED_VOICES  pipelines kept in memory (default 2)
    VL_MCP_KEEP_TEMP      1 = keep TTS temp files
    VL_MCP_DEBUG          1 = verbose stderr logging
    VL_MCP_POWERSHELL     explicit powershell.exe path (Windows)

CLI:
    python virtuallive_mcp.py            # run the MCP stdio server
    python virtuallive_mcp.py --check    # print voice_status JSON and exit
    python virtuallive_mcp.py --version
"""
from __future__ import annotations

import json
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid

MCP_DIR = os.path.dirname(os.path.abspath(__file__))
SERVER_NAME = "virtuallive"
SERVER_VERSION = "1.3.1"
MCP_PROTOCOL_VERSION = "2025-03-26"  # legacy default; echoed if the client asks for a supported one
SUPPORTED_PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05", "2024-10-07")
SR_OUT = 48000
SR_NET = 16000
VOICE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
REQUIRED_VOICE_FILES = ("voice.onnx", "index.npy")
BASE_MODEL_FILES = ("contentvec.onnx", "rmvpe.onnx", "mel_basis.npy")
IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"
_CREATE_NO_WINDOW = 0x08000000 if IS_WIN else 0

INSTRUCTIONS = (
    "VirtualLive MCP server: speak text or convert audio with the user's local RVC voices "
    "(RVC v2 ONNX, 48 kHz, local GPU/CPU). Use list_voices to see installed voice ids; "
    "use speak to voice text (TTS -> RVC) and convert_audio to convert an audio file. "
    "Omit pitch for automatic pitch matching to the voice; pass pitch=0 to keep the source pitch. "
    "Outputs are saved as WAV/MP3 files and returned as absolute paths. Audio is processed locally."
)


# --------------------------------------------------------------------------- #
# paths / environment
# --------------------------------------------------------------------------- #
def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or "").strip() or default


def _abs(p: str) -> str:
    return os.path.abspath(os.path.expanduser(p))


class _Paths:
    root = ""
    voices_dir = ""
    models_dir = ""
    cache_dir = ""
    out_dir = ""


def _init_paths() -> _Paths:
    """Resolve paths the same way the app does (vl/paths.py + env overrides)."""
    p = _Paths()
    root = _abs(_env("VL_ROOT") or os.path.dirname(MCP_DIR))
    # Let vl.paths resolve everything consistently when the checkout is intact.
    os.environ.setdefault("VL_ROOT", root)
    if not _env("VL_MODELS_DIR") and _env("VL_BASE_MODELS_DIR"):
        os.environ["VL_MODELS_DIR"] = _env("VL_BASE_MODELS_DIR")
    if not _env("VL_VOICES_DIR") and _env("RVC_VOICES_DIR"):
        os.environ["VL_VOICES_DIR"] = _env("RVC_VOICES_DIR")
    if not _env("VL_MODELS_DIR") and _env("RVC_MODELS_DIR"):
        os.environ["VL_MODELS_DIR"] = _env("RVC_MODELS_DIR")
    if root not in sys.path:
        sys.path.insert(0, root)
    try:
        from vl import paths as vp  # noqa: PLC0415

        p.root = vp.ROOT
        p.voices_dir = vp.VOICES_DIR
        p.models_dir = vp.BASE_MODELS_DIR
        p.cache_dir = vp.CACHE_DIR
    except Exception:  # noqa: BLE001 - mcp/ may be copied standalone
        p.root = root
        p.voices_dir = _abs(_env("VL_VOICES_DIR") or os.path.join(root, "voice", "voices"))
        p.models_dir = _abs(_env("VL_MODELS_DIR") or os.path.join(root, "cloud-pack", "voice"))
        p.cache_dir = _abs(_env("VL_CACHE_DIR") or os.path.join(root, "cache"))
    p.out_dir = _abs(_env("VL_MCP_OUT_DIR") or os.path.join(p.cache_dir, "mcp"))
    return p


PATHS = _init_paths()
VOICES_DIR = PATHS.voices_dir
MODELS_DIR = PATHS.models_dir
OUT_DIR = PATHS.out_dir
ROOT = PATHS.root


# --------------------------------------------------------------------------- #
# logging (stderr only)
# --------------------------------------------------------------------------- #
_LOG_LOCK = threading.Lock()
_DEBUG = _env("VL_MCP_DEBUG") == "1"


def _log(msg: str, level: str = "info") -> None:
    if level == "debug" and not _DEBUG:
        return
    try:
        stamp = time.strftime("%H:%M:%S") + (".%03d" % int((time.time() % 1) * 1000))
        line = "[virtuallive-mcp %s] %s%s\n" % (stamp, "DEBUG: " if level == "debug" else "", msg)
        with _LOG_LOCK:
            sys.stderr.write(line)
            sys.stderr.flush()
    except Exception:  # noqa: BLE001 - logging must never break the protocol
        pass


# --------------------------------------------------------------------------- #
# errors / state
# --------------------------------------------------------------------------- #
class RpcError(Exception):
    """JSON-RPC protocol error (bad request / invalid params / unknown method)."""

    def __init__(self, code: int, message: str, data=None):
        super().__init__(message)
        self.code = int(code)
        self.message = str(message)
        self.data = data


class ToolFailure(Exception):
    """Tool execution error -> reported as a tool result with isError=true."""


class _State:
    def __init__(self) -> None:
        self.model_lock = threading.Lock()        # serialises pipeline load + ONNX runs
        self.pipelines = {}                        # voice_id -> (RVCPipeline, load_sec)
        self.pipeline_order = []                   # LRU ids
        self.tts_cache = None
        self.tts_lock = threading.Lock()
        self.play_lock = threading.Lock()
        self.play_thread = None
        self.play_error = ""
        self.play_voice = ""
        self.play_started = 0.0


STATE = _State()


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def _read_json(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _write_json_atomic(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _file_size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _base_models_state() -> dict:
    files = {}
    for fn in BASE_MODEL_FILES:
        fp = os.path.join(MODELS_DIR, fn)
        files[fn] = {"present": os.path.isfile(fp) and _file_size(fp) > 1000, "size_bytes": _file_size(fp)}
    return {"dir": MODELS_DIR, "files": files, "ready": all(v["present"] for v in files.values())}


def _base_models_ready() -> bool:
    return _base_models_state()["ready"]


def _ort_info() -> dict:
    try:
        import onnxruntime as ort  # noqa: PLC0415

        avail = [str(x) for x in ort.get_available_providers()]
        # "Listed" is not "usable": onnxruntime-gpu lists CUDA even when CUDA/cuDNN
        # DLLs are missing (it then emits huge native stderr warnings and falls back).
        gpu = next((x for x in ("DmlExecutionProvider", "CUDAExecutionProvider", "CoreMLExecutionProvider",
                                "ROCMExecutionProvider") if x in avail), None)
        usable = gpu
        if gpu == "CUDAExecutionProvider":
            usable = "CUDAExecutionProvider" if _cuda_libs_ok() else None
        return {"available": True, "version": getattr(ort, "__version__", ""), "providers": avail,
                "gpu_provider": usable, "listed_gpu_provider": gpu, "error": ""}
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "version": "", "providers": [], "gpu_provider": None,
                "listed_gpu_provider": None, "error": "%s: %s" % (type(exc).__name__, exc)}


def _cuda_libs_ok() -> bool:
    """Best-effort check that onnxruntime-gpu's CUDA runtime (cuBLAS/cuDNN) is loadable.

    onnxruntime-gpu lists CUDAExecutionProvider even when the required DLLs are
    absent; using it then prints scary native errors and falls back to CPU.
    Torch's bundled CUDA libraries (if torch is installed) are added to PATH so
    the CUDA provider can find cuBLAS/cuDNN, matching the app's local server.
    Never imports torch (importing it is slow and can deadlock import locks).
    """
    try:
        import ctypes  # noqa: PLC0415
        import glob  # noqa: PLC0415
        import importlib.util  # noqa: PLC0415

        # If torch is installed, put its bundled CUDA DLL dir on PATH (cheap: no import).
        try:
            spec = importlib.util.find_spec("torch")
            if spec and spec.origin:
                tlib = os.path.join(os.path.dirname(spec.origin), "lib")
                if os.path.isdir(tlib) and tlib not in os.environ.get("PATH", "").split(os.pathsep):
                    os.environ["PATH"] = tlib + os.pathsep + os.environ.get("PATH", "")
        except Exception:  # noqa: BLE001
            pass
        # Try loading cuBLASLt (the first CUDA library onnxruntime needs) by name/path.
        for name in ("cublasLt64_12.dll", "cublasLt64_11.dll"):
            try:
                ctypes.WinDLL(name)
                return True
            except OSError:
                pass
        for pat in (r"C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v12*\bin\cublasLt64_12.dll",
                    r"C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA\v11*\bin\cublasLt64_11.dll"):
            for cand in glob.glob(pat):
                try:
                    ctypes.WinDLL(cand)
                    return True
                except OSError:
                    pass
        for name in ("cublasLt64_12.dll", "cublasLt64_11.dll"):
            try:
                spec = importlib.util.find_spec("torch")
                if spec and spec.origin:
                    cand = os.path.join(os.path.dirname(spec.origin), "lib", name)
                    if os.path.isfile(cand):
                        ctypes.WinDLL(cand)
                        return True
            except OSError:
                pass
        return False
    except Exception:  # noqa: BLE001
        return False


def _pick_providers() -> list:
    """Execution providers for the direct ONNX pipeline (DirectML -> usable CUDA -> CPU)."""
    mode = _env("VL_MCP_PROVIDER", "auto").lower()
    info = _ort_info()
    if not info["available"]:
        raise ToolFailure("onnxruntime недоступен: %s" % info["error"])
    avail = info["providers"]
    if mode == "cpu":
        return ["CPUExecutionProvider"]
    if mode in ("dml", "directml"):
        if "DmlExecutionProvider" in avail:
            return ["DmlExecutionProvider", "CPUExecutionProvider"]
        raise ToolFailure("VL_MCP_PROVIDER=dml, но DirectML недоступен (провайдеры: %s)" % ", ".join(avail))
    if mode == "cuda":
        if "CUDAExecutionProvider" in avail and _cuda_libs_ok():
            return ["CUDAExecutionProvider", "CPUExecutionProvider"]
        raise ToolFailure("VL_MCP_PROVIDER=cuda, но CUDA-библиотеки onnxruntime недоступны (провайдеры: %s). "
                          "Установите CUDA 12/cuDNN 9 или используйте VL_MCP_PROVIDER=cpu." % ", ".join(avail))
    if mode not in ("auto", ""):
        raise ToolFailure("Неизвестный VL_MCP_PROVIDER=%r (auto|dml|cuda|cpu)" % mode)
    if "DmlExecutionProvider" in avail:
        return ["DmlExecutionProvider", "CPUExecutionProvider"]
    if "CUDAExecutionProvider" in avail and _cuda_libs_ok():
        return ["CUDAExecutionProvider", "CPUExecutionProvider"]
    return ["CPUExecutionProvider"]


# --------------------------------------------------------------------------- #
# voice library (mirrors voice/voices.py + voice/server_streaming.py semantics)
# --------------------------------------------------------------------------- #
def _load_registry() -> dict:
    reg = _read_json(os.path.join(VOICES_DIR, "voices.json"))
    reg.setdefault("default", "")
    if not isinstance(reg.get("voices"), list):
        reg["voices"] = []
    return reg


def _scan_voices() -> tuple[list, str, dict]:
    """Installed valid voices (disk + registry/meta enrichment), default id, registry."""
    reg = _load_registry()
    by_id = {v["id"]: v for v in reg.get("voices", []) if isinstance(v, dict) and v.get("id")}
    out: list = []
    if os.path.isdir(VOICES_DIR):
        for name in sorted(os.listdir(VOICES_DIR)):
            d = os.path.join(VOICES_DIR, name)
            if not os.path.isdir(d) or not VOICE_ID_RE.match(name):
                continue
            if not all(os.path.isfile(os.path.join(d, fn)) for fn in REQUIRED_VOICE_FILES):
                continue
            entry = by_id.get(name, {})
            meta: dict = {}
            for fn in ("meta.json", "rvc.json"):
                meta.update(_read_json(os.path.join(d, fn)))
            mname = str(meta.get("name") or "").strip()
            if mname.lower() in ("voice", "rvc_voice", "voice_export"):
                mname = ""
            f0 = entry.get("f0_median") or meta.get("f0_median") or 0
            try:
                f0 = float(f0)
            except (TypeError, ValueError):
                f0 = 0.0
            out.append({
                "id": name,
                "name": str(entry.get("name") or mname or name),
                "base": str(entry.get("base") or meta.get("base") or ""),
                "epochs": entry.get("epochs") or meta.get("epochs") or meta.get("onnx_epoch") or 0,
                "f0_median": f0,
                "register": str(entry.get("register") or meta.get("register") or ""),
                "default": False,
                "dir": d,
            })
    valid = {v["id"] for v in out}
    default = str(reg.get("default") or "")
    if default not in valid:
        default = out[0]["id"] if out else ""
    for v in out:
        v["default"] = v["id"] == default
    return out, default, reg


def _resolve_voice(arg) -> dict:
    """Voice id or display name -> voice dict. None/empty -> registry default."""
    voices, default, _reg = _scan_voices()
    if not voices:
        raise ToolFailure(
            "Голоса не установлены (нет ни одного голоса с voice.onnx + index.npy в %s). "
            "Установите голос во вкладке «Установка» приложения VirtualLive или обучите его во вкладке «Голос», "
            "либо укажите другую папку через VL_VOICES_DIR." % VOICES_DIR
        )
    want = str(arg or "").strip()
    if not want:
        want = default or voices[0]["id"]
    pool = [v for v in voices if v["id"] == want]
    if not pool:
        pool = [v for v in voices if v["id"].casefold() == want.casefold()]
    if not pool:
        pool = [v for v in voices if v["name"].casefold() == want.casefold()]
    if not pool:
        pool = [v for v in voices if v["id"].casefold().startswith(want.casefold())]
    if not pool:
        raise ToolFailure(
            "Голос %r не найден. Установленные голоса: %s. Используйте list_voices, чтобы увидеть id и имена."
            % (want, ", ".join("%s (%s)" % (v["id"], v["name"]) for v in voices))
        )
    if len(pool) > 1:
        exact = [v for v in pool if v["id"] == want or v["name"] == want]
        if exact:
            pool = exact
        else:
            raise ToolFailure("Неоднозначный голос %r: подходят %s. Укажите точный id."
                              % (want, ", ".join(v["id"] for v in pool)))
    return pool[0]


# --------------------------------------------------------------------------- #
# audio helpers
# --------------------------------------------------------------------------- #
def _load_audio(path: str):
    """Read any supported audio file -> (float32 mono, sr)."""
    import numpy as np  # noqa: PLC0415
    import soundfile as sf  # noqa: PLC0415

    try:
        data, sr = sf.read(path, dtype="float32", always_2d=False)
    except Exception as exc:  # noqa: BLE001 - try ffmpeg (m4a/aac/webm/...)
        data, sr = _ffmpeg_decode(path, exc)
    x = np.asarray(data, dtype=np.float32)
    if x.ndim > 1:
        x = x.mean(axis=1)
    x = x.reshape(-1)
    if x.size == 0 or int(sr) <= 0:
        raise ToolFailure("Аудиофайл пустой или повреждён: %s" % path)
    return x, int(sr)


def _ffmpeg_decode(path: str, first_exc: Exception):
    import numpy as np  # noqa: PLC0415
    import soundfile as sf  # noqa: PLC0415

    ff = None
    try:
        import imageio_ffmpeg  # noqa: PLC0415

        cand = imageio_ffmpeg.get_ffmpeg_exe()
        if cand and os.path.isfile(cand):
            ff = cand
    except Exception:  # noqa: BLE001
        ff = None
    if not ff:
        ff = shutil.which("ffmpeg") or ""
    if not ff:
        raise ToolFailure(
            "Не удалось прочитать аудиофайл %s (%s: %s); ffmpeg не найден. Используйте WAV/MP3/FLAC/OGG."
            % (path, type(first_exc).__name__, first_exc)
        )
    tmpdir = os.path.join(OUT_DIR, "_tmp")
    os.makedirs(tmpdir, exist_ok=True)
    tmp = os.path.join(tmpdir, "dec_%s.wav" % uuid.uuid4().hex[:12])
    try:
        p = subprocess.run([ff, "-y", "-hide_banner", "-loglevel", "error", "-i", path, "-ac", "1", "-ar", "48000", tmp],
                           capture_output=True, timeout=180, creationflags=_CREATE_NO_WINDOW)
        if p.returncode != 0 or not os.path.isfile(tmp):
            err = (p.stderr or b"").decode("utf-8", "replace").strip()[-400:]
            raise ToolFailure("ffmpeg не смог декодировать %s: %s" % (path, err or "exit %s" % p.returncode))
        data, sr = sf.read(tmp, dtype="float32", always_2d=False)
        return np.asarray(data, dtype=np.float32), int(sr)
    except ToolFailure:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ToolFailure("Не удалось декодировать %s через ffmpeg: %s: %s" % (path, type(exc).__name__, exc))
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _resample(x, sr_in: int, sr_out: int):
    """Polyphase resample, float32 mono (same math as rvc_onnx.resample_audio)."""
    import numpy as np  # noqa: PLC0415
    from scipy.signal import resample_poly  # noqa: PLC0415

    x = np.asarray(x, dtype=np.float32).reshape(-1)
    if sr_in == sr_out or x.size == 0:
        return x.copy()
    g = math.gcd(int(sr_in), int(sr_out))
    return resample_poly(x, int(sr_out // g), int(sr_in // g)).astype(np.float32)


def _write_audio(path: str, audio, sr: int = SR_OUT, fmt: str = "wav") -> None:
    import numpy as np  # noqa: PLC0415
    import soundfile as sf  # noqa: PLC0415

    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    y = np.clip(np.asarray(audio, dtype=np.float32).reshape(-1), -1.0, 1.0)
    if fmt == "mp3":
        try:
            sf.write(path, y, int(sr), format="MP3", subtype="MPEG_LAYER_III")
            return
        except Exception as exc:  # noqa: BLE001 - fall back to ffmpeg
            _log("soundfile MP3 failed (%s); using ffmpeg" % exc)
            ff = None
            try:
                import imageio_ffmpeg  # noqa: PLC0415

                cand = imageio_ffmpeg.get_ffmpeg_exe()
                if cand and os.path.isfile(cand):
                    ff = cand
            except Exception:  # noqa: BLE001
                pass
            ff = ff or shutil.which("ffmpeg") or ""
            if not ff:
                raise ToolFailure("Не удалось записать MP3 (нет кодировщика MP3); используйте format=wav.")
            tmpdir = os.path.join(OUT_DIR, "_tmp")
            os.makedirs(tmpdir, exist_ok=True)
            tmp = os.path.join(tmpdir, "enc_%s.wav" % uuid.uuid4().hex[:12])
            try:
                sf.write(tmp, y, int(sr), subtype="PCM_16")
                p = subprocess.run([ff, "-y", "-hide_banner", "-loglevel", "error", "-i", tmp,
                                    "-codec:a", "libmp3lame", "-q:a", "4", path],
                                   capture_output=True, timeout=180, creationflags=_CREATE_NO_WINDOW)
                if p.returncode != 0 or not os.path.isfile(path):
                    err = (p.stderr or b"").decode("utf-8", "replace").strip()[-300:]
                    raise ToolFailure("ffmpeg не смог записать MP3: %s" % (err or "exit %s" % p.returncode))
            finally:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
        return
    sf.write(path, y, int(sr), subtype="PCM_16")


def _estimate_f0_hz(audio, sr: int) -> float:
    """Cheap autocorrelation f0 estimate (median over voiced 40 ms frames), Hz; 0 if unknown.

    Used only to pick the automatic pitch shift so a voice receives f0 in the
    range it was trained on; not a replacement for RMVPE.
    """
    import numpy as np  # noqa: PLC0415

    try:
        x = np.asarray(audio, dtype=np.float32).reshape(-1)
        if sr != SR_NET:
            x = _resample(x, sr, SR_NET)
        win = int(0.04 * SR_NET)
        hop = int(0.01 * SR_NET)
        lo, hi = int(SR_NET / 500), int(SR_NET / 60)
        if x.size < win * 2:
            return 0.0
        f0s = []
        for s in range(0, x.size - win + 1, hop):
            fr = x[s:s + win].astype(np.float32)
            fr = fr - float(fr.mean())
            e = float(np.dot(fr, fr))
            if e < 1e-4:
                continue
            ac = np.correlate(fr, fr, mode="full")[win - 1:]
            if ac[0] <= 0:
                continue
            ac = ac / ac[0]
            seg = ac[lo:hi]
            if seg.size < 4:
                continue
            i = int(np.argmax(seg))
            peak = float(seg[i])
            if peak < 0.4:
                continue
            lag = float(lo + i)
            if 0 < i < seg.size - 1:
                a, b, c = float(seg[i - 1]), float(seg[i]), float(seg[i + 1])
                denom = a - 2.0 * b + c
                if abs(denom) > 1e-9:
                    lag += 0.5 * (a - c) / denom
            if lag > 0:
                f0s.append(SR_NET / lag)
        return float(np.median(f0s)) if f0s else 0.0
    except Exception:  # noqa: BLE001
        return 0.0


def _resolve_pitch(pitch_arg, audio, sr: int, target_f0: float):
    """(pitch_semitones, mode, source_f0_hz, target_f0_hz).

    pitch_arg None/omitted -> "auto": shift source f0 to the voice's f0_median
    (clamped to +/-12 semitones, rounded to 0.5).  Explicit number -> manual.
    """
    src = _estimate_f0_hz(audio, sr)
    target = float(target_f0 or 0.0)
    if pitch_arg is not None:
        p = float(pitch_arg)
        if not math.isfinite(p):
            raise RpcError(-32602, "'pitch' must be a finite number of semitones")
        if p < -24.0 or p > 24.0:
            raise RpcError(-32602, "'pitch' must be within -24..24 semitones")
        return p, "manual", src, target
    if target > 0 and src > 0:
        shift = 12.0 * math.log2(target / src)
        shift = max(-12.0, min(12.0, shift))
        shift = round(shift * 2.0) / 2.0
        if abs(shift) < 0.25:
            shift = 0.0
        return shift, "auto", src, target
    return 0.0, "default", src, target


def _fmt_pitch(pitch_applied: float, mode: str, src: float, target: float) -> str:
    if mode == "auto" and src > 0 and target > 0:
        return "pitch %+.1f st (auto: %.1f Hz -> %.1f Hz)" % (pitch_applied, src, target)
    if mode == "manual":
        return "pitch %+.1f st (manual)" % pitch_applied
    if mode == "server_default":
        return "pitch %+.1f st (set on the local RVC server)" % pitch_applied
    return "pitch %+.1f st" % pitch_applied


# --------------------------------------------------------------------------- #
# output paths / formats
# --------------------------------------------------------------------------- #
def _normalize_format(fmt_arg, output_arg) -> str:
    fmt = str(fmt_arg or "").strip().lower()
    if fmt in ("wav", "wave", "pcm"):
        return "wav"
    if fmt in ("mp3",):
        return "mp3"
    if fmt:
        raise RpcError(-32602, "'format' must be 'wav' or 'mp3' (got %r)" % fmt_arg)
    if output_arg:
        ext = os.path.splitext(str(output_arg))[1].lower()
        if ext == ".mp3":
            return "mp3"
        if ext in (".wav", ".wave"):
            return "wav"
    return "wav"


def _resolve_output_path(output_arg, fmt: str, kind: str, voice_id: str) -> str:
    """Return final output file path (absolute). Default: <cache>/mcp/<kind>_<voice>_<ts>.<ext>."""
    stamp = time.strftime("%Y%m%d_%H%M%S")
    base = "%s_%s_%s_%s" % (kind, re.sub(r"[^A-Za-z0-9_.-]+", "_", voice_id or "voice"), stamp, uuid.uuid4().hex[:4])
    if not output_arg:
        path = os.path.join(OUT_DIR, base + "." + fmt)
    else:
        path = _abs(str(output_arg))
        if os.path.isdir(path):
            path = os.path.join(path, base + "." + fmt)
        else:
            stem, ext = os.path.splitext(path)
            if not ext:
                path = path + "." + fmt
            elif ext.lower() in (".wav", ".wave", ".mp3"):
                if (fmt == "mp3" and ext.lower() != ".mp3") or (fmt == "wav" and ext.lower() == ".mp3"):
                    path = stem + "." + fmt
            else:
                path = path + "." + fmt
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    return path


# --------------------------------------------------------------------------- #
# direct ONNX conversion (voice/rvc_onnx.py, cached pipeline)
# --------------------------------------------------------------------------- #
def _get_pipeline(voice: dict):
    """Load/cache RVCPipeline for a voice. Must be called with STATE.model_lock held."""
    voice_id = voice["id"]
    cached = STATE.pipelines.get(voice_id)
    if cached is not None:
        try:
            STATE.pipeline_order.remove(voice_id)
        except ValueError:
            pass
        STATE.pipeline_order.append(voice_id)
        return cached[0], cached[1], True
    try:
        from voice import rvc_onnx  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001 - standalone mcp/ fallback: voice/ dir on sys.path
        voice_dir = os.path.join(ROOT, "voice")
        if os.path.isdir(voice_dir) and voice_dir not in sys.path:
            sys.path.insert(0, voice_dir)
        try:
            import rvc_onnx  # type: ignore  # noqa: PLC0415
        except Exception as exc2:  # noqa: BLE001
            raise ToolFailure("Не удалось импортировать voice/rvc_onnx.py: %s: %s" % (type(exc2).__name__, exc2))
    providers = _pick_providers()
    cfg = rvc_onnx.RVCConfig(
        voice_dir=voice["dir"],
        models_dir=MODELS_DIR,
        pitch=0.0,
        index_rate=float(_env("VL_MCP_INDEX_RATE", "1.0")),
        protect=0.33,
        providers=providers,
        verbose=True,
    )
    t0 = time.perf_counter()
    _log("loading RVC pipeline for voice %r (providers=%s) ..." % (voice_id, providers))
    pipe = rvc_onnx.RVCPipeline(cfg)
    load_sec = time.perf_counter() - t0
    _log("pipeline for %r ready in %.2fs (voice providers=%s)" % (voice_id, load_sec, pipe.voice_providers))
    STATE.pipelines[voice_id] = (pipe, load_sec)
    STATE.pipeline_order.append(voice_id)
    try:
        max_cached = max(1, int(_env("VL_MCP_MAX_CACHED_VOICES", "2")))
    except ValueError:
        max_cached = 2
    while len(STATE.pipeline_order) > max_cached:
        old = STATE.pipeline_order.pop(0)
        STATE.pipelines.pop(old, None)
        try:
            import gc  # noqa: PLC0415

            gc.collect()
        except Exception:  # noqa: BLE001
            pass
        _log("evicted cached pipeline %r (cache limit %d)" % (old, max_cached))
    return pipe, load_sec, False


def _direct_convert(audio, sr: int, voice: dict, pitch: float):
    """Convert with the in-process RVCPipeline. Returns (y48, info)."""
    with STATE.model_lock:
        pipe, load_sec, cached = _get_pipeline(voice)
        t0 = time.perf_counter()
        y = pipe.convert(audio, sr, pitch_shift=float(pitch))
        dt = time.perf_counter() - t0
    import numpy as np  # noqa: PLC0415

    y = np.asarray(y, dtype=np.float32).reshape(-1)
    providers = list(getattr(pipe, "voice_providers", []) or [])
    info = {
        "engine": "direct_onnx",
        "backend": "rvc_onnx.RVCPipeline",
        "providers": providers,
        "provider": providers[0] if providers else "",
        "pipeline_cached": bool(cached),
        "load_sec": round(0.0 if cached else load_sec, 2),
        "convert_sec": round(dt, 2),
    }
    return y, info


# --------------------------------------------------------------------------- #
# fallback: conversion through a running local RVC server (server_streaming.py)
# --------------------------------------------------------------------------- #
def _http_json(url: str, timeout: float = 3.0):
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _http_post(url: str, data: bytes, timeout: float, headers: dict | None = None) -> bytes:
    req = urllib.request.Request(url, data=data, method="POST", headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except urllib.error.HTTPError as exc:
        body = b""
        try:
            body = exc.read()
        except Exception:  # noqa: BLE001
            pass
        msg = body.decode("utf-8", "replace")[:400]
        raise RuntimeError("HTTP %s %s: %s" % (exc.code, url, msg))


def _server_candidates() -> list:
    env = _env("VL_MCP_SERVER_URL")
    out = [env.rstrip("/")] if env else []
    for port in (8765, 8767):
        u = "http://127.0.0.1:%d" % port
        if u not in out:
            out.append(u)
    return out


def _probe_servers(require_ready: bool = False):
    """Return list of {url, reachable, ...health}; optionally first ready server."""
    found = []
    for url in _server_candidates():
        try:
            info = _http_json(url + "/health", timeout=1.5)
            if not isinstance(info, dict):
                info = {}
            rec = {
                "url": url,
                "reachable": True,
                "ready": bool(info.get("ready")),
                "voice": info.get("voice", ""),
                "voice_name": info.get("voice_name", ""),
                "providers": info.get("providers", []),
                "pitch": info.get("pitch"),
                "index_rate": info.get("index_rate"),
                "block_samples": info.get("block_samples"),
                "ctx_samples": info.get("ctx_samples"),
                "fade_samples": info.get("fade_samples"),
            }
        except Exception as exc:  # noqa: BLE001
            rec = {"url": url, "reachable": False, "ready": False, "error": "%s: %s" % (type(exc).__name__, exc)}
        found.append(rec)
        if require_ready and rec.get("ready"):
            return rec
    return found if not require_ready else None


def _server_convert(audio, sr: int, voice: dict, pitch_manual):
    """Convert through a running local RVC server's /convert endpoint.

    The streaming server converts in fixed blocks (ctx+block @16 kHz -> block+fade
    @48 kHz); this mirrors voice/client_rvc.py's stitching to convert a whole file.
    The server applies its own configured pitch (per-chunk pitch override is not
    part of the protocol), so the server pitch is reported as pitch_applied.
    """
    import numpy as np  # noqa: PLC0415

    health = _probe_servers(require_ready=True)
    if not health:
        raise RuntimeError("локальный RVC-сервер не найден на 127.0.0.1:8765/8767 (GET /health)")
    url = health["url"]
    vid = voice["id"]
    if str(health.get("voice") or "") != vid:
        _log("switching local RVC server (%s) voice -> %s" % (url, vid))
        body = _http_post(url + "/voice?id=" + urllib.parse.quote(vid), b"", timeout=240,
                          headers={"Content-Length": "0"})
        res = json.loads(body.decode("utf-8", "replace") or "{}")
        if not res.get("ok"):
            raise RuntimeError("сервер не смог переключиться на голос %r: %s" % (vid, res.get("error") or res))
        health = _http_json(url + "/health", timeout=5.0)
        if not health.get("ready"):
            raise RuntimeError("сервер не готов после переключения голоса")
    ctx = int(health["ctx_samples"])
    block = int(health["block_samples"])
    fade = int(health["fade_samples"])
    sr_in = int(health.get("sr_in") or SR_NET)

    x16 = _resample(audio, sr, sr_in)
    n_orig = int(x16.size)
    pad = (-n_orig) % block
    if pad:
        x16 = np.concatenate([x16, np.zeros(pad, dtype=np.float32)])
    n_blocks = int(x16.size // block)

    t0 = time.perf_counter()
    hist = np.zeros(ctx, dtype=np.float32)
    prev_tail = None
    t_fade = np.linspace(0.0, 1.0, fade * 3, endpoint=False, dtype=np.float32) if fade > 0 else None
    chunks = []
    first = True
    for i in range(n_blocks):
        blk = np.ascontiguousarray(x16[i * block:(i + 1) * block], dtype=np.float32)
        ctx16 = hist[-ctx:] if ctx > 0 else np.zeros(0, dtype=np.float32)
        if ctx > 0:
            hist = np.concatenate([hist, blk])[-ctx:]
        payload = np.concatenate([ctx16, blk]).astype("<f4", copy=False)
        seg_bytes = _http_post(
            "%s/convert?ctx=%d&block=%d&fade=%d" % (url, ctx, block, fade),
            payload.tobytes(), timeout=max(60.0, 30.0 + block / float(sr_in) * 8.0),
            headers={"Content-Type": "application/octet-stream"},
        )
        seg = np.frombuffer(seg_bytes, dtype="<f4").astype(np.float32)
        want = (block + fade) * 3
        if seg.size < want:
            seg = np.pad(seg, (0, want - seg.size))
        seg = seg[:want]
        if first:
            out = seg[fade * 3:fade * 3 + block * 3].copy()
            first = False
        else:
            out = seg[:block * 3].copy()
            if prev_tail is not None and fade * 3 > 0:
                n = min(fade * 3, out.size, prev_tail.size)
                out[:n] = prev_tail[-n:] * (1.0 - t_fade[:n]) + out[:n] * t_fade[:n]
        prev_tail = seg[block * 3:block * 3 + fade * 3].copy()
        if out.size < block * 3:
            out = np.pad(out, (0, block * 3 - out.size))
        chunks.append(out)
    y = np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.float32)
    y = y[:n_orig * 3].astype(np.float32)
    dt = time.perf_counter() - t0
    srv_pitch = float(health.get("pitch") or 0.0)
    info = {
        "engine": "http_server",
        "server_url": url,
        "providers": health.get("providers", []),
        "provider": (health.get("providers") or [""])[0],
        "blocks": n_blocks,
        "server_pitch": srv_pitch,
        "convert_sec": round(dt, 2),
    }
    if pitch_manual is not None and abs(float(pitch_manual) - srv_pitch) > 0.01:
        info["pitch_warning"] = (
            "локальный RVC-сервер применяет свою настройку pitch=%+.1f; запрошенный pitch=%+.1f не применён"
            % (srv_pitch, float(pitch_manual))
        )
    return y, info


def _convert_with_fallback(audio, sr: int, voice: dict, pitch: float, pitch_arg, target_f0: float):
    """Direct ONNX first (auto mode), then the running local server."""
    pref = _env("VL_MCP_ENGINE", "auto").lower()
    if pref not in ("auto", "direct", "server"):
        raise ToolFailure("Неизвестный VL_MCP_ENGINE=%r (auto|direct|server)" % pref)
    errors: list = []
    want_direct = pref in ("auto", "direct")
    want_server = pref in ("auto", "server")
    voice_files_ok = all(os.path.isfile(os.path.join(voice["dir"], fn)) for fn in REQUIRED_VOICE_FILES)
    base_ok = _base_models_ready()
    if want_direct and not base_ok:
        missing = [f for f, v in _base_models_state()["files"].items() if not v["present"]]
        errors.append("direct: не установлены базовые модели RVC (%s) в %s" % (", ".join(missing), MODELS_DIR))
        if pref == "direct":
            raise ToolFailure(
                "Базовые модели RVC не установлены (%s). Скачайте их во вкладке «Установка» приложения VirtualLive "
                "или положите в %s; либо запустите локальный RVC-сервер и используйте VL_MCP_ENGINE=server."
                % (", ".join(missing), MODELS_DIR)
            )
        want_direct = False
    if want_direct and not voice_files_ok:
        raise ToolFailure("Голос %r повреждён: нет voice.onnx/index.npy в %s" % (voice["id"], voice["dir"]))
    if want_direct:
        try:
            return _direct_convert(audio, sr, voice, pitch)
        except ToolFailure:
            raise
        except Exception as exc:  # noqa: BLE001
            _log("direct conversion failed: %s: %s\n%s" % (type(exc).__name__, exc, traceback.format_exc()))
            errors.append("direct: %s: %s" % (type(exc).__name__, exc))
            if pref == "direct":
                raise ToolFailure("Прямая ONNX-конвертация не удалась (%s: %s). Проверьте голос и базовые модели." % (type(exc).__name__, exc))
    if want_server:
        try:
            return _server_convert(audio, sr, voice, pitch_arg)
        except ToolFailure:
            raise
        except Exception as exc:  # noqa: BLE001
            _log("server conversion failed: %s: %s" % (type(exc).__name__, exc))
            errors.append("server: %s: %s" % (type(exc).__name__, exc))
    hint = (
        "Проверьте: 1) голос установлен (list_voices), 2) базовые модели в %s (voice_status), "
        "3) для запасного пути запущен локальный RVC-сервер на 127.0.0.1:8765/8767." % MODELS_DIR
    )
    raise ToolFailure("Не удалось конвертировать аудио. " + " | ".join(errors) + ". " + hint)


# --------------------------------------------------------------------------- #
# TTS
# --------------------------------------------------------------------------- #
_SAPI_PS1 = r'''
param([string]$CfgPath = "")
$ErrorActionPreference = "Stop"
$cfgPath = $CfgPath
if (-not $cfgPath) { $cfgPath = $env:VL_MCP_TTS_CFG }

function Write-Info([string]$infoPath, $obj) {
  $json = $obj | ConvertTo-Json -Compress -Depth 6
  [IO.File]::WriteAllText($infoPath, $json, (New-Object System.Text.UTF8Encoding($false)))
}

function Pick-Voice($list) {
  $arr = @($list | Sort-Object Name)
  $nd = @($arr | Where-Object { $_.Name -notlike "*Desktop*" })
  if ($nd.Count -gt 0) { return $nd[0] }
  return $arr[0]
}

$infoPath = ""
try {
  $cfg = [IO.File]::ReadAllText($cfgPath, [Text.Encoding]::UTF8) | ConvertFrom-Json
  $infoPath = [string]$cfg.info
  Add-Type -AssemblyName System.Speech
  $synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
  try {
    $all = @($synth.GetInstalledVoices() | Where-Object { $_.Enabled } | ForEach-Object { $_.VoiceInfo })
    $names = @($all | ForEach-Object { $_.Name })
    if ([string]$cfg.mode -eq "voices") {
      $vs = @($all | ForEach-Object { @{ name = $_.Name; culture = $_.Culture.Name; gender = $_.Gender.ToString() } })
      Write-Info $infoPath @{ ok = $true; mode = "voices"; voices = $vs; count = $vs.Count }
      exit 0
    }
    $wantVoice = [string]$cfg.voice
    $wantCulture = [string]$cfg.culture
    $fallback = [string]$cfg.fallback
    if ($wantVoice -or $wantCulture) {
      # Explicit voice, or explicit language (auto-detected from the text): do NOT
      # silently use a voice of another language -- the caller may retry with
      # another shell (pwsh sees more voices than Windows PowerShell 5.1).
      $picked = $null
      if ($wantVoice) {
        $picked = @($all | Where-Object { $_.Name -eq $wantVoice }) | Select-Object -First 1
        if (-not $picked) { $picked = @($all | Where-Object { $_.Name -like ("*" + $wantVoice + "*") }) | Select-Object -First 1 }
        if (-not $picked) { throw ("TTS voice not found: " + $wantVoice + " (installed: " + ($names -join ", ") + ")") }
      } else {
        $cands = @($all | Where-Object { $_.Culture.Name -like ($wantCulture + "*") })
        if ($cands.Count -gt 0) { $picked = Pick-Voice $cands }
      }
      if (-not $picked) {
        $cands2 = @()
        if ($fallback) { $cands2 = @($all | Where-Object { $_.Culture.Name -like ($fallback + "*") }) }
        $other = ($cands2 | Select-Object -First 1)
        $otherName = ""
        if ($other) { $otherName = $other.Name }
        Write-Info $infoPath @{ ok = $false; mode = "synthesize"; error = ("no SAPI voice for culture " + $wantCulture); want_culture = $wantCulture; installed = $names; culture_fallback = $otherName }
        exit 3
      }
      $synth.SelectVoice($picked.Name)
    } else {
      # No language hint at all: let SAPI pick its default voice.
      $picked = $synth.Voice
    }
    $rate = 0
    if ($null -ne $cfg.rate) { $rate = [int]$cfg.rate }
    if ($rate -lt -10) { $rate = -10 }
    if ($rate -gt 10) { $rate = 10 }
    $synth.Rate = $rate
    $synth.SetOutputToWaveFile([string]$cfg.out)
    $synth.Speak([string]$cfg.text)
    Write-Info $infoPath @{ ok = $true; mode = "synthesize"; voice = $picked.Name; culture = $picked.Culture.Name; gender = $picked.Gender.ToString(); matched = $true; requested_voice = $wantVoice; requested_culture = $wantCulture; rate = $rate; installed = $names }
    exit 0
  } finally {
    try { $synth.Dispose() } catch {}
  }
} catch {
  $msg = $_.Exception.Message
  if ($infoPath) {
    $inst = @()
    try { $inst = @($synth.GetInstalledVoices() | ForEach-Object { $_.VoiceInfo.Name }) } catch {}
    try { Write-Info $infoPath @{ ok = $false; mode = "synthesize"; error = $msg; installed = $inst } } catch {}
  }
  [Console]::Error.WriteLine($msg)
  exit 2
}
'''

_TTS_SCRIPT = None


def _ensure_tts_script() -> str:
    global _TTS_SCRIPT
    if _TTS_SCRIPT and os.path.isfile(_TTS_SCRIPT):
        return _TTS_SCRIPT
    path = os.path.join(OUT_DIR, "_sapi_tts.ps1")
    data = _SAPI_PS1.encode("utf-8-sig")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        old = None
        if os.path.isfile(path):
            try:
                with open(path, "rb") as f:
                    old = f.read()
            except OSError:
                old = None
        if old != data:
            tmp = path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
    except OSError as exc:
        raise ToolFailure("Не удалось записать вспомогательный скрипт TTS (%s): %s" % (path, exc))
    _TTS_SCRIPT = path
    return path


def _powershell_candidates() -> list:
    """PowerShell executables to try for the SAPI helper, best first.

    pwsh 7 usually sees all installed SAPI voices (incl. non-"Desktop" OneCore
    ones); Windows PowerShell 5.1 is the fallback and may see a different
    subset.  VL_MCP_POWERSHELL overrides the order.
    """
    out: list = []
    exe = _env("VL_MCP_POWERSHELL")
    if exe and os.path.isfile(exe):
        out.append(exe)
    for cand in (shutil.which("pwsh"), shutil.which("pwsh.exe"), shutil.which("powershell.exe"), shutil.which("powershell")):
        if cand and os.path.isfile(cand) and cand not in out:
            out.append(cand)
    sysroot = os.environ.get("SystemRoot") or r"C:\Windows"
    cand = os.path.join(sysroot, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    if os.path.isfile(cand) and cand not in out:
        out.append(cand)
    if not out:
        raise ToolFailure("PowerShell не найден (нужен для Windows SAPI TTS); установите pwsh или Windows PowerShell")
    return out


def _powershell_exe() -> str:
    """First candidate PowerShell (kept for backwards compatibility)."""
    return _powershell_candidates()[0]


def _integrity_level() -> dict:
    """Process integrity level (Windows): {"level": "Low"|"Medium"|"High"|"System"|"", "sid": "S-1-16-..."}.

    A Low-integrity (sandbox/restricted) process cannot use Windows SAPI voices
    ("No voice installed on the system or none available with the current
    security setting"), while the installed VirtualLive app runs at Medium.
    """
    if not IS_WIN:
        return {"level": "", "sid": ""}
    try:
        import ctypes  # noqa: PLC0415
        from ctypes import wintypes  # noqa: PLC0415

        adv = ctypes.WinDLL("advapi32", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        TOKEN_QUERY = 0x0008
        TokenIntegrityLevel = 25

        class _SID_AND_ATTRIBUTES(ctypes.Structure):
            _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

        adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
        adv.OpenProcessToken.restype = wintypes.BOOL
        adv.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                            wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        adv.GetTokenInformation.restype = wintypes.BOOL
        adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p)]
        adv.ConvertSidToStringSidW.restype = wintypes.BOOL
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        tok = wintypes.HANDLE()
        if not adv.OpenProcessToken(k32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(tok)):
            return {"level": "", "sid": "", "error": "OpenProcessToken failed: %s" % ctypes.get_last_error()}
        try:
            size = wintypes.DWORD(0)
            adv.GetTokenInformation(tok, TokenIntegrityLevel, None, 0, ctypes.byref(size))
            if size.value == 0:
                return {"level": "", "sid": "", "error": "GetTokenInformation size=0"}
            buf = ctypes.create_string_buffer(size.value)
            if not adv.GetTokenInformation(tok, TokenIntegrityLevel, buf, size.value, ctypes.byref(size)):
                return {"level": "", "sid": "", "error": "GetTokenInformation failed: %s" % ctypes.get_last_error()}
            sa = _SID_AND_ATTRIBUTES.from_buffer(buf)
            psid = ctypes.c_wchar_p()
            sid = ""
            if adv.ConvertSidToStringSidW(sa.Sid, ctypes.byref(psid)):
                sid = psid.value or ""
                try:
                    k32.LocalFree(ctypes.cast(psid, ctypes.c_void_p))
                except Exception:  # noqa: BLE001
                    pass
            level = ""
            rid = 0
            try:
                rid = int(sid.rsplit("-", 1)[-1]) if sid else 0
                level = {0x0000: "Untrusted", 0x1000: "Low", 0x2000: "Medium", 0x2100: "MediumPlus",
                         0x3000: "High", 0x4000: "System"}.get(rid, "0x%x" % rid)
            except Exception:  # noqa: BLE001
                pass
            return {"level": level, "sid": sid, "rid": rid}
        finally:
            try:
                k32.CloseHandle(tok)
            except Exception:  # noqa: BLE001
                pass
    except Exception as exc:  # noqa: BLE001
        return {"level": "", "sid": "", "error": "%s: %s" % (type(exc).__name__, exc)}


def _is_low_integrity() -> bool:
    return _integrity_level().get("level") in ("Low", "Untrusted")


def _sapi_run(cfg: dict, timeout: float = 240.0, exe: str = "") -> dict:
    """Run the SAPI helper script with a UTF-8 JSON config; returns its info JSON."""
    ps1 = _ensure_tts_script()
    tmpdir = os.path.join(OUT_DIR, "_tmp")
    os.makedirs(tmpdir, exist_ok=True)
    tag = uuid.uuid4().hex[:12]
    cfg_path = os.path.join(tmpdir, "tts_%s.json" % tag)
    info_path = os.path.join(tmpdir, "tts_%s.info.json" % tag)
    payload = dict(cfg)
    payload["info"] = info_path
    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    env = dict(os.environ)
    env["VL_MCP_TTS_CFG"] = cfg_path
    shell = exe or _powershell_exe()
    cmd = [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", ps1]
    t0 = time.time()
    try:
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=timeout, env=env,
                                  creationflags=_CREATE_NO_WINDOW)
        except subprocess.TimeoutExpired:
            raise ToolFailure("TTS (SAPI) не ответил за %d с" % int(timeout))
        info = _read_json(info_path)
        err = b""
        if proc.stderr:
            err = proc.stderr
        if not info.get("ok"):
            msg = str(info.get("error") or "")
            extra = ""
            if info.get("installed"):
                extra = " (видны голоса: %s)" % ", ".join(str(x) for x in info.get("installed"))
            if not msg and err:
                msg = err.decode("utf-8", "replace").strip() or err.decode("cp866", "replace").strip()
            if not msg:
                msg = "powershell exit code %s" % proc.returncode
            raise ToolFailure("TTS (SAPI) не сработал: %s%s" % (msg, extra))
        info["_elapsed_sec"] = round(time.time() - t0, 2)
        return info
    finally:
        for p in (cfg_path, info_path):
            if _env("VL_MCP_KEEP_TEMP") != "1":
                try:
                    os.remove(p)
                except OSError:
                    pass


def _detect_lang(text: str, override: str = "auto") -> str:
    """Pick a TTS language from the text: Cyrillic dominates unless it is a tiny fraction.

    Brand names / Latin words in Russian text (e.g. "Привет, это VirtualLive")
    must not flip the TTS to English: Cyrillic wins when it makes up at least
    a third of the letters (or when there are >= 3 Cyrillic letters and no
    more than twice as many Latin ones).
    """
    ov = (override or "auto").strip().lower()
    if ov in ("ru", "en"):
        return ov
    cyr = len(re.findall(r"[А-Яа-яЁё]", text))
    lat = len(re.findall(r"[A-Za-z]", text))
    if cyr > 0 and (lat == 0 or (cyr >= 3 and cyr * 2 >= lat)):
        return "ru"
    if lat > 0:
        return "en"
    return ""


def _tts_voices_info(force: bool = False) -> dict:
    """Installed TTS voices (cached). Used by voice_status."""
    with STATE.tts_lock:
        if STATE.tts_cache is not None and not force:
            return STATE.tts_cache
        info = {"engine": "", "available": False, "voices": [], "binary": "", "error": ""}
        try:
            if IS_WIN:
                info["engine"] = "sapi"
                seen: dict = {}
                errors: list = []
                for exe in _powershell_candidates():
                    try:
                        res = _sapi_run({"mode": "voices"}, timeout=90.0, exe=exe)
                        vs = res.get("voices") or []
                        if isinstance(vs, dict):
                            vs = [vs]
                        for v in vs:
                            key = str(v.get("name") or "")
                            if key and key not in seen:
                                seen[key] = v
                        if not vs:
                            errors.append("%s: 0 voices" % os.path.basename(exe))
                    except Exception as exc:  # noqa: BLE001
                        errors.append("%s: %s" % (os.path.basename(exe), exc))
                info["voices"] = list(seen.values())
                info["available"] = bool(seen)
                info["integrity"] = _integrity_level()
                info["low_integrity"] = _is_low_integrity()
                if not seen:
                    info["error"] = "; ".join(errors)[:500] or "SAPI voices not visible"
                elif _is_low_integrity():
                    info["warning"] = ("процесс запущен с Low integrity: SAPI может не видеть голоса при синтезе; "
                                       "запускайте из обычной пользовательской сессии")
            elif IS_MAC:
                info["engine"] = "say"
                binp = shutil.which("say") or ""
                info["binary"] = binp
                info["available"] = bool(binp)
                if binp:
                    info["voices"] = _say_voices(binp)
            else:
                exe = shutil.which("espeak-ng") or shutil.which("espeak") or ""
                info["engine"] = "espeak-ng" if exe.endswith("espeak-ng") else "espeak"
                info["binary"] = exe
                info["available"] = bool(exe)
        except Exception as exc:  # noqa: BLE001
            info["error"] = "%s: %s" % (type(exc).__name__, exc)
        STATE.tts_cache = info
        return info


def _say_voices(binp: str) -> list:
    try:
        p = subprocess.run([binp, "-v", "?"], capture_output=True, timeout=30)
        text = (p.stdout or b"").decode("utf-8", "replace")
        out = []
        for line in text.splitlines():
            m = re.match(r"^(.+?)\s{2,}([a-z]{2}_[A-Z]{2})\b", line.strip())
            if m:
                out.append({"name": m.group(1).strip(), "culture": m.group(2).replace("_", "-"), "gender": ""})
        return out
    except Exception:  # noqa: BLE001
        return []


def _low_il_note() -> str:
    if not _is_low_integrity():
        return ""
    return (" Процесс запущен с низким уровнем целостности (Low integrity, напр. из песочницы/ограниченного "
            "токена): Windows SAPI не видит голоса. Запустите сервер из обычной пользовательской сессии "
            "(или установленное приложение VirtualLive) — там SAPI работает.")


def _tts_windows(text: str, lang: str, voice_hint: str, rate: int, wav: str):
    """SAPI synthesis with PowerShell-shell fallback and honest language reporting.

    Tries each available PowerShell (pwsh then Windows PowerShell) because they
    may see different sets of installed voices.  If the requested language is
    not available but other voices are, falls back to the default voice and
    reports that honestly in a warning.  If nothing works (e.g. Low-integrity
    process), raises with a diagnostic hint.
    """
    culture = ""
    if not voice_hint:
        if lang == "ru":
            culture = "ru-RU"
        elif lang == "en":
            culture = "en-US"
    last_err = ""
    notes: list = []
    shells = _powershell_candidates()
    if voice_hint:
        # User explicitly asked for a TTS voice: use it, but if it has a different
        # language than the text, report that honestly instead of claiming a match.
        for exe in shells:
            try:
                info = _sapi_run({"mode": "synthesize", "text": text, "out": wav, "voice": voice_hint,
                                  "culture": "", "fallback": "", "rate": int(rate)}, timeout=180.0, exe=exe)
                if not (os.path.isfile(wav) and _file_size(wav) > 500):
                    last_err = "SAPI не создал WAV-файл"
                    continue
                voice_culture = str(info.get("culture") or "")
                voice_lang = "ru" if voice_culture.startswith("ru") else ("en" if voice_culture.startswith("en") else "")
                matched = (not lang) or (not voice_lang) or (voice_lang == lang)
                warning = ""
                if not matched:
                    warning = ("выбран явный TTS-голос %s (%s), но текст определён как %s — произношение может "
                               "не соответствовать языку." % (info.get("voice") or voice_hint, voice_culture or "?", lang))
                return {
                    "wav_path": wav, "engine": "sapi", "voice": info.get("voice") or "",
                    "culture": voice_culture, "language": lang,
                    "language_matched": matched, "installed": info.get("installed") or [],
                    "elapsed_sec": info.get("_elapsed_sec"), "warning": warning,
                    "rate": info.get("rate", rate), "shell": os.path.basename(exe),
                }
            except ToolFailure as exc:
                msg = str(exc)
                last_err = msg
                if "TTS voice not found" in msg:
                    # wrong explicit voice: no point trying another shell (same SAPI store)
                    break
                notes.append("%s: %s" % (os.path.basename(exe), msg))
            except Exception as exc:  # noqa: BLE001
                last_err = "%s: %s" % (type(exc).__name__, exc)
                notes.append("%s: %s" % (os.path.basename(exe), last_err))
        detail = "; ".join(notes[:3]) if notes else (last_err or "неизвестная ошибка")
        detail = detail.replace("TTS (SAPI) не сработал: ", "")
        raise ToolFailure("TTS (SAPI) не сработал: %s%s" % (detail, _low_il_note()))
    for exe in shells:
        try:
            info = _sapi_run({"mode": "synthesize", "text": text, "out": wav, "voice": voice_hint or "",
                              "culture": culture, "fallback": "", "rate": int(rate)}, timeout=180.0, exe=exe)
            if os.path.isfile(wav) and _file_size(wav) > 500:
                return {
                    "wav_path": wav, "engine": "sapi", "voice": info.get("voice") or "",
                    "culture": info.get("culture") or "", "language": lang,
                    "language_matched": True, "installed": info.get("installed") or [],
                    "elapsed_sec": info.get("_elapsed_sec"), "warning": "",
                    "rate": info.get("rate", rate), "shell": os.path.basename(exe),
                }
            last_err = "SAPI не создал WAV-файл"
            notes.append("%s: %s" % (os.path.basename(exe), last_err))
        except ToolFailure as exc:
            msg = str(exc)
            last_err = msg
            if "no SAPI voice for culture" in msg:
                notes.append("%s: нет голоса для языка %s" % (os.path.basename(exe), lang))
            else:
                notes.append("%s: %s" % (os.path.basename(exe), msg))
        except Exception as exc:  # noqa: BLE001
            last_err = "%s: %s" % (type(exc).__name__, exc)
            notes.append("%s: %s" % (os.path.basename(exe), last_err))
    # Requested language unavailable: fall back to any installed voice, honestly.
    if not voice_hint and culture:
        for exe in shells:
            try:
                info = _sapi_run({"mode": "synthesize", "text": text, "out": wav, "voice": "",
                                  "culture": "", "fallback": "", "rate": int(rate)}, timeout=180.0, exe=exe)
                if os.path.isfile(wav) and _file_size(wav) > 500:
                    warning = ("SAPI-голос для языка %s не установлен (или недоступен этому процессу); "
                               "использован голос по умолчанию %s (%s) — произношение может быть неточным."
                               % (lang, info.get("voice") or "?", info.get("culture") or "?"))
                    return {
                        "wav_path": wav, "engine": "sapi", "voice": info.get("voice") or "",
                        "culture": info.get("culture") or "", "language": lang,
                        "language_matched": False, "installed": info.get("installed") or [],
                        "elapsed_sec": info.get("_elapsed_sec"), "warning": warning,
                        "rate": info.get("rate", rate), "shell": os.path.basename(exe),
                    }
            except Exception as exc:  # noqa: BLE001
                last_err = str(exc)
                continue
    detail = last_err or "неизвестная ошибка"
    if notes:
        detail = "; ".join(notes[:3])
    raise ToolFailure("TTS (SAPI) не сработал: %s%s" % (detail, _low_il_note()))


def _tts_synthesize(text: str, lang: str, voice_hint: str, rate: int) -> dict:
    """Synthesize text to a temporary WAV/AIFF. Returns info incl. wav_path."""
    tmpdir = os.path.join(OUT_DIR, "_tmp")
    os.makedirs(tmpdir, exist_ok=True)
    tag = uuid.uuid4().hex[:12]
    if IS_WIN:
        wav = os.path.join(tmpdir, "tts_%s.wav" % tag)
        return _tts_windows(text, lang, voice_hint, rate, wav)
    if IS_MAC:
        binp = shutil.which("say")
        if not binp:
            raise ToolFailure("TTS недоступен: macOS say не найден")
        aiff = os.path.join(tmpdir, "tts_%s.aiff" % tag)
        voices = _say_voices(binp)
        picked = None
        if voice_hint:
            picked = next((v for v in voices if v["name"].lower() == voice_hint.lower() or voice_hint.lower() in v["name"].lower()), None)
        else:
            want = "ru_RU" if lang == "ru" else ("en_US" if lang == "en" else "")
            if want:
                picked = next((v for v in voices if v["culture"].replace("-", "_") == want), None)
        cmd = [binp]
        if picked:
            cmd += ["-v", picked["name"]]
        wpm = max(90, min(300, 180 + int(rate) * 15))
        cmd += ["-r", str(wpm), "-o", aiff, "--data-format=LEI16@22050", text]
        t0 = time.time()
        try:
            p = subprocess.run(cmd, capture_output=True, timeout=240)
        except subprocess.TimeoutExpired:
            raise ToolFailure("TTS (say) не ответил за 240 с")
        if p.returncode != 0 or not os.path.isfile(aiff):
            err = (p.stderr or b"").decode("utf-8", "replace").strip()[-400:]
            raise ToolFailure("TTS (say) не сработал: %s" % (err or "exit %s" % p.returncode))
        matched = bool(picked) if (voice_hint or lang) else True
        warning = ""
        if not voice_hint and lang and not picked:
            warning = "macOS-голос для языка %s не найден; использован голос по умолчанию." % lang
        return {
            "wav_path": aiff, "engine": "say", "voice": (picked or {}).get("name", "default"),
            "culture": (picked or {}).get("culture", ""), "language": lang,
            "language_matched": matched, "installed": [v["name"] for v in voices],
            "elapsed_sec": round(time.time() - t0, 2), "warning": warning, "rate": rate,
        }
    # Linux: espeak-ng / espeak
    exe = shutil.which("espeak-ng") or shutil.which("espeak")
    if not exe:
        raise ToolFailure("TTS недоступен: установите espeak-ng (или espeak). Пример: sudo apt install espeak-ng")
    wav = os.path.join(tmpdir, "tts_%s.wav" % tag)
    cmd = [exe, "-w", wav, "-s", str(max(80, min(450, 160 + int(rate) * 15)))]
    if voice_hint:
        cmd += ["-v", voice_hint]
    elif lang:
        cmd += ["-v", lang]
    cmd += [text]
    t0 = time.time()
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=240)
    except subprocess.TimeoutExpired:
        raise ToolFailure("TTS (espeak) не ответил за 240 с")
    if p.returncode != 0 or not os.path.isfile(wav) or _file_size(wav) < 200:
        err = (p.stderr or b"").decode("utf-8", "replace").strip()[-400:]
        raise ToolFailure("TTS (espeak) не сработал: %s" % (err or "exit %s" % p.returncode))
    return {
        "wav_path": wav, "engine": os.path.basename(exe), "voice": voice_hint or lang or "default",
        "culture": lang, "language": lang, "language_matched": True,
        "installed": [], "elapsed_sec": round(time.time() - t0, 2), "warning": "", "rate": rate,
    }


# --------------------------------------------------------------------------- #
# playback
# --------------------------------------------------------------------------- #
def _stop_playback() -> bool:
    try:
        import sounddevice as sd  # noqa: PLC0415

        sd.stop()
    except Exception as exc:  # noqa: BLE001
        _log("stop_playback: %s" % exc)
    t = STATE.play_thread
    if t is not None and t.is_alive():
        t.join(timeout=1.5)
    return bool(t is not None and t.is_alive())


def _start_playback(y, sr: int = SR_OUT) -> dict:
    """Start non-blocking playback of float32 audio; returns {played, play_error}."""
    import numpy as np  # noqa: PLC0415

    try:
        import sounddevice as sd  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001
        return {"played": False, "play_error": "sounddevice недоступен: %s: %s" % (type(exc).__name__, exc)}
    dev = _env("VL_MCP_PLAY_DEVICE") or None
    try:
        gain = float(_env("VL_MCP_PLAY_GAIN", "0.9"))
    except ValueError:
        gain = 0.9
    audio = np.clip(np.asarray(y, dtype=np.float32).reshape(-1) * gain, -1.0, 1.0)
    if audio.size == 0:
        return {"played": False, "play_error": "пустое аудио"}
    STATE.play_error = ""
    with STATE.play_lock:
        try:
            sd.stop()
        except Exception:  # noqa: BLE001
            pass
        old = STATE.play_thread
        if old is not None and old.is_alive():
            old.join(timeout=1.0)

        def _run():
            try:
                sd.play(audio, int(sr), device=dev, blocking=True)
            except Exception as exc2:  # noqa: BLE001
                STATE.play_error = "%s: %s" % (type(exc2).__name__, exc2)
                _log("playback failed: %s" % STATE.play_error)

        t = threading.Thread(target=_run, name="virtuallive-playback", daemon=True)
        STATE.play_thread = t
        STATE.play_started = time.time()
        t.start()
        time.sleep(0.15)
        if STATE.play_error:
            return {"played": False, "play_error": STATE.play_error}
        return {"played": True, "play_error": ""}


# --------------------------------------------------------------------------- #
# tools
# --------------------------------------------------------------------------- #
def _tool_list_voices(args: dict) -> dict:
    voices, default, reg = _scan_voices()
    data = {
        "voices": [{k: v[k] for k in ("id", "name", "default", "base", "epochs", "f0_median", "register")} for v in voices],
        "default": default,
        "count": len(voices),
        "voices_dir": VOICES_DIR,
    }
    if voices:
        ids = ", ".join(v["id"] for v in voices)
        summary = "Установлено голосов: %d (по умолчанию: %s). Доступные id: %s." % (len(voices), default, ids)
    else:
        summary = ("Голоса не установлены. Установите голос во вкладке «Установка» приложения VirtualLive "
                   "(или обучите во вкладке «Голос»); папка голосов: %s." % VOICES_DIR)
    return _ok(summary, data)


def _tool_voice_status(args: dict) -> dict:
    voices, default, _reg = _scan_voices()
    base = _base_models_state()
    ort = _ort_info()
    servers = _probe_servers(require_ready=False)
    tts = _tts_voices_info()
    loaded = []
    for vid in STATE.pipeline_order:
        item = STATE.pipelines.get(vid)
        if item is not None:
            pipe, load_sec = item
            loaded.append({"voice": vid, "providers": list(getattr(pipe, "voice_providers", []) or []),
                           "load_sec": round(load_sec, 2),
                           "index_backend": (pipe.index.device if getattr(pipe, "index", None) is not None else "none")})
    ready_server = next((s for s in servers if s.get("reachable") and s.get("ready")), None)
    data = {
        "server": {"name": SERVER_NAME, "version": SERVER_VERSION, "protocol": SUPPORTED_PROTOCOLS},
        "root": ROOT,
        "voices_dir": VOICES_DIR,
        "out_dir": OUT_DIR,
        "voices_count": len(voices),
        "default_voice": default,
        "base_models": base,
        "base_models_ready": base["ready"],
        "onnxruntime": ort,
        "engine": {
            "mode": _env("VL_MCP_ENGINE", "auto"),
            "provider_mode": _env("VL_MCP_PROVIDER", "auto"),
            "gpu_provider": ort.get("gpu_provider"),
            "device": "gpu" if ort.get("gpu_provider") else ("cpu" if ort.get("available") else "unavailable"),
            "loaded_pipelines": loaded,
        },
        "local_server": {
            "url": ready_server["url"] if ready_server else "",
            "ready": bool(ready_server),
            "probes": [{k: s.get(k) for k in ("url", "reachable", "ready", "voice", "providers", "pitch", "error") if k in s}
                       for s in servers],
        },
        "tts": tts,
        "tts_ready": bool(tts.get("available")),
        "integrity": _integrity_level(),
        "max_text_chars": _max_text(),
        "max_audio_seconds": _max_audio_seconds(),
    }
    parts = []
    if base["ready"]:
        parts.append("базовые модели RVC на месте")
    else:
        miss = [f for f, v in base["files"].items() if not v["present"]]
        parts.append("НЕТ базовых моделей RVC: %s" % ", ".join(miss))
    parts.append("голосов: %d (по умолчанию: %s)" % (len(voices), default or "—"))
    if ready_server:
        parts.append("локальный RVC-сервер отвечает на %s (голос %s, pitch %s)" %
                     (ready_server["url"], ready_server.get("voice") or "?", ready_server.get("pitch")))
    else:
        parts.append("локальный RVC-сервер не запущен (не обязателен: сервер конвертирует сам через ONNX)")
    if ort.get("available"):
        parts.append("onnxruntime %s, провайдеры: %s%s" % (
            ort.get("version") or "?", ", ".join(ort.get("providers") or []),
            " (GPU: %s)" % ort["gpu_provider"] if ort.get("gpu_provider") else " (только CPU)"))
    else:
        parts.append("onnxruntime НЕДОСТУПЕН: %s" % (ort.get("error") or "?"))
    if tts.get("available"):
        parts.append("TTS: %s, голосов: %d" % (tts.get("engine"), len(tts.get("voices") or [])))
        if tts.get("low_integrity"):
            parts.append("ВНИМАНИЕ: процесс запущен с низким уровнем целостности (Low integrity) — "
                         "Windows SAPI может не видеть голоса при синтезе; запускайте из обычной "
                         "пользовательской сессии (в установленном приложении всё работает)")
    else:
        parts.append("TTS НЕДОСТУПЕН (%s)%s" % (tts.get("engine") or "?", (": " + tts["error"]) if tts.get("error") else ""))
    if loaded:
        parts.append("в памяти: %s" % ", ".join("%s (%s)" % (x["voice"], x["providers"][0] if x["providers"] else "?") for x in loaded))
    return _ok("VirtualLive MCP %s. %s." % (SERVER_VERSION, "; ".join(parts)), data)


def _max_text() -> int:
    try:
        return max(1, int(_env("VL_MCP_MAX_TEXT", "3000")))
    except ValueError:
        return 3000


def _max_audio_seconds() -> float:
    try:
        return max(1.0, float(_env("VL_MCP_MAX_AUDIO_SECONDS", "600")))
    except ValueError:
        return 600.0


def _require_input(args: dict, key: str, what: str) -> str:
    val = args.get(key)
    if not isinstance(val, str) or not val.strip():
        raise RpcError(-32602, "'%s' is required and must be a non-empty string (%s)" % (key, what))
    return val.strip()


def _opt_number(args: dict, key: str, lo: float, hi: float):
    if key not in args or args[key] is None:
        return None
    val = args[key]
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise RpcError(-32602, "'%s' must be a number" % key)
    f = float(val)
    if not math.isfinite(f):
        raise RpcError(-32602, "'%s' must be a finite number" % key)
    if f < lo or f > hi:
        raise RpcError(-32602, "'%s' must be within %s..%s" % (key, lo, hi))
    return f


def _opt_str(args: dict, key: str) -> str:
    if key not in args or args[key] is None:
        return ""
    val = args[key]
    if not isinstance(val, str):
        raise RpcError(-32602, "'%s' must be a string" % key)
    return val.strip()


def _read_input_audio(input_arg: str, source: str):
    """Resolve + read input audio; returns (x, sr, abs_path, duration_s)."""
    path = _abs(input_arg)
    if not os.path.isfile(path):
        raise ToolFailure(
            "Входной аудиофайл не найден: %s. Укажите существующий путь (wav/mp3/flac/ogg/m4a); "
            "относительные пути считаются от корня VirtualLive (%s)." % (path, ROOT)
        )
    x, sr = _load_audio(path)
    dur = x.size / float(sr)
    limit = _max_audio_seconds()
    if dur > limit:
        raise ToolFailure("Аудио длиннее %.0f с (%.1f с). Сократите файл или увеличьте VL_MCP_MAX_AUDIO_SECONDS."
                          % (limit, dur))
    return x, sr, path, dur


def _tool_convert_audio(args: dict) -> dict:
    input_arg = _require_input(args, "input", "path to an audio file")
    voice_arg = _opt_str(args, "voice")
    output_arg = _opt_str(args, "output")
    pitch_arg = _opt_number(args, "pitch", -24.0, 24.0)
    fmt = _normalize_format(args.get("format"), output_arg)
    voice = _resolve_voice(voice_arg)
    x, sr, in_path, in_dur = _read_input_audio(input_arg, "convert_audio")
    target_f0 = float(voice.get("f0_median") or 0.0)
    pitch, mode, src_f0, target_f0 = _resolve_pitch(pitch_arg, x, sr, target_f0)
    out_path = _resolve_output_path(output_arg, fmt, "convert", voice["id"])
    t0 = time.perf_counter()
    y, cinfo = _convert_with_fallback(x, sr, voice, pitch, pitch_arg, target_f0)
    total = time.perf_counter() - t0
    _write_audio(out_path, y, SR_OUT, fmt)
    dur_out = y.size / float(SR_OUT)
    applied = float(cinfo.get("server_pitch")) if cinfo.get("engine") == "http_server" else float(pitch)
    p_mode = "server_default" if cinfo.get("engine") == "http_server" else mode
    cinfo.update({"total_sec": round(total, 2), "pitch_applied": applied, "pitch_mode": p_mode})
    data = {
        "output": out_path,
        "saved_to": out_path,
        "duration_s": round(dur_out, 3),
        "sample_rate": SR_OUT,
        "format": fmt,
        "bytes": _file_size(out_path),
        "voice": voice["id"],
        "voice_name": voice["name"],
        "pitch_applied": applied,
        "pitch_mode": p_mode,
        "source_f0_hz": round(src_f0, 1) if src_f0 else 0.0,
        "target_f0_hz": round(target_f0, 1) if target_f0 else 0.0,
        "conversion": cinfo,
        "input": {"path": in_path, "duration_s": round(in_dur, 3), "sample_rate": sr},
    }
    summary = (
        "Готово: %s (%.2f с, %d Гц, %s, %.1f КБ). Голос: %s (%s); %s; движок: %s%s."
        % (out_path, dur_out, SR_OUT, fmt, _file_size(out_path) / 1024.0, voice["name"], voice["id"],
           _fmt_pitch(applied, p_mode, src_f0, target_f0), cinfo.get("engine"),
           (" (%s)" % cinfo.get("providers", [""])[0]) if cinfo.get("providers") else "")
    )
    if cinfo.get("pitch_warning"):
        summary += " Внимание: " + cinfo["pitch_warning"] + "."
    return _ok(summary, data)


def _tool_speak(args: dict) -> dict:
    raw_text = args.get("text")
    if not isinstance(raw_text, str):
        raise RpcError(-32602, "'text' is required and must be a string")
    text = raw_text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        raise RpcError(-32602, "'text' must not be empty")
    max_chars = _max_text()
    if len(text) > max_chars:
        raise ToolFailure(
            "Текст слишком длинный: %d символов (максимум %d за один вызов). Разбейте на части "
            "или увеличьте VL_MCP_MAX_TEXT." % (len(text), max_chars)
        )
    voice_arg = _opt_str(args, "voice")
    output_arg = _opt_str(args, "output")
    pitch_arg = _opt_number(args, "pitch", -24.0, 24.0)
    rate_arg = _opt_number(args, "rate", -10.0, 10.0)
    if "play" in args and args["play"] is not None and not isinstance(args["play"], bool):
        raise RpcError(-32602, "'play' must be a boolean")
    play = bool(args.get("play", False))
    fmt = _normalize_format(args.get("format"), output_arg)
    voice = _resolve_voice(voice_arg)

    lang_override = _env("VL_MCP_TTS_LANG", "auto")
    lang = _detect_lang(text, lang_override)
    if lang_override.lower() in ("ru", "en"):
        lang = lang_override.lower()
    voice_hint = _opt_str(args, "tts_voice") or _env("VL_MCP_TTS_VOICE", "")
    rate = int(round(rate_arg if rate_arg is not None else float(_env("VL_MCP_TTS_RATE", "0") or 0)))
    rate = max(-10, min(10, rate))

    t_start = time.perf_counter()
    tts = _tts_synthesize(text, lang, voice_hint, rate)
    tts_wav = tts["wav_path"]
    keep_tts = _env("VL_MCP_KEEP_TEMP") == "1"
    try:
        x, sr = _load_audio(tts_wav)
        tts_dur = x.size / float(sr)
        target_f0 = float(voice.get("f0_median") or 0.0)
        pitch, mode, src_f0, target_f0 = _resolve_pitch(pitch_arg, x, sr, target_f0)
        out_path = _resolve_output_path(output_arg, fmt, "speak", voice["id"])
        t0 = time.perf_counter()
        y, cinfo = _convert_with_fallback(x, sr, voice, pitch, pitch_arg, target_f0)
        conv_total = time.perf_counter() - t0
        _write_audio(out_path, y, SR_OUT, fmt)
    except Exception:
        # keep the TTS wav for debugging/retry and tell the caller where it is
        if os.path.isfile(tts_wav):
            _log("speak failed; TTS wav kept at %s" % tts_wav)
        raise
    else:
        if not keep_tts:
            try:
                os.remove(tts_wav)
            except OSError:
                pass
    dur_out = y.size / float(SR_OUT)
    applied = float(cinfo.get("server_pitch")) if cinfo.get("engine") == "http_server" else float(pitch)
    p_mode = "server_default" if cinfo.get("engine") == "http_server" else mode
    cinfo.update({"total_sec": round(conv_total, 2), "pitch_applied": applied, "pitch_mode": p_mode})
    play_res = {"played": False, "play_error": ""}
    if play:
        play_res = _start_playback(y, SR_OUT)
    total_sec = time.perf_counter() - t_start
    tts_out = {k: v for k, v in tts.items() if k not in ("wav_path", "installed")}
    tts_out["installed_voices"] = tts.get("installed") or []
    tts_out["wav_duration_s"] = round(tts_dur, 3)
    tts_out["wav_sample_rate"] = sr
    data = {
        "output": out_path,
        "saved_to": out_path,
        "duration_s": round(dur_out, 3),
        "sample_rate": SR_OUT,
        "format": fmt,
        "bytes": _file_size(out_path),
        "voice": voice["id"],
        "voice_name": voice["name"],
        "text": text,
        "text_length": len(text),
        "tts": tts_out,
        "pitch_applied": applied,
        "pitch_mode": p_mode,
        "source_f0_hz": round(src_f0, 1) if src_f0 else 0.0,
        "target_f0_hz": round(target_f0, 1) if target_f0 else 0.0,
        "conversion": cinfo,
        "played": bool(play_res.get("played")),
        "play_error": play_res.get("play_error", ""),
        "total_sec": round(total_sec, 2),
    }
    lang_note = ""
    if tts.get("warning"):
        lang_note = " Внимание: " + tts["warning"]
    elif lang and tts.get("language_matched") is False:
        lang_note = " Внимание: голос TTS для языка %s не найден." % lang
    play_note = ""
    if play:
        if play_res.get("played"):
            play_note = "; воспроизведение запущено на устройстве вывода"
        else:
            play_note = "; воспроизвести не удалось (%s)" % (play_res.get("play_error") or "нет аудиоустройства")
    summary = (
        "Озвучено: %s (%.2f с, %d Гц, %s, %.1f КБ). Голос: %s (%s); TTS: %s [%s, %s]; %s; движок: %s%s.%s%s"
        % (out_path, dur_out, SR_OUT, fmt, _file_size(out_path) / 1024.0, voice["name"], voice["id"],
           tts.get("engine"), tts.get("voice") or "?", tts.get("culture") or (lang or "default"),
           _fmt_pitch(applied, p_mode, src_f0, target_f0), cinfo.get("engine"),
           (" (%s)" % cinfo.get("providers", [""])[0]) if cinfo.get("providers") else "",
           play_note, lang_note)
    )
    if cinfo.get("pitch_warning"):
        summary += " Внимание: " + cinfo["pitch_warning"] + "."
    return _ok(summary, data)


def _tool_set_default_voice(args: dict) -> dict:
    want = args.get("voice")
    if not isinstance(want, str) or not want.strip():
        raise RpcError(-32602, "'voice' is required and must be a non-empty string (voice id from list_voices)")
    voice = _resolve_voice(want)
    reg = _load_registry()
    reg["default"] = voice["id"]
    # make sure the entry exists in the registry so the app UI shows the default
    entries = reg.get("voices") or []
    if not any(isinstance(v, dict) and v.get("id") == voice["id"] for v in entries):
        entries.append({"id": voice["id"], "name": voice["name"], "base": voice.get("base") or "",
                        "epochs": voice.get("epochs") or 0, "f0_median": voice.get("f0_median") or 0,
                        "register": voice.get("register") or ""})
        reg["voices"] = entries
    try:
        _write_json_atomic(os.path.join(VOICES_DIR, "voices.json"), reg)
    except OSError as exc:
        raise ToolFailure("Не удалось сохранить voices.json в %s: %s" % (VOICES_DIR, exc))
    data = {"default": voice["id"], "voice": voice["id"], "name": voice["name"], "registry": os.path.join(VOICES_DIR, "voices.json")}
    return _ok("Голос по умолчанию: %s (%s)." % (voice["name"], voice["id"]), data)


def _tool_stop_playback(args: dict) -> dict:
    was = _stop_playback()
    data = {"stopped": True, "was_playing": bool(was)}
    return _ok("Воспроизведение остановлено." if was else "Воспроизведение не запущено (останавливать нечего).", data)


TOOLS = {
    "list_voices": _tool_list_voices,
    "voice_status": _tool_voice_status,
    "convert_audio": _tool_convert_audio,
    "speak": _tool_speak,
    "set_default_voice": _tool_set_default_voice,
    "stop_playback": _tool_stop_playback,
}

NO_ARGS_SCHEMA = {"type": "object", "properties": {}, "additionalProperties": False}

TOOL_DEFS = [
    {
        "name": "list_voices",
        "description": (
            "List installed VirtualLive RVC voices (id, display name, default flag, base, epochs, f0_median, register). "
            "Call this first to learn which voice ids can be passed to speak / convert_audio. "
            "Список установленных RVC-голосов: id, имя, голос по умолчанию."
        ),
        "inputSchema": NO_ARGS_SCHEMA,
    },
    {
        "name": "voice_status",
        "description": (
            "Report local readiness: base RVC models, installed voices, local RVC streaming server on 127.0.0.1:8765/8767, "
            "onnxruntime providers (DirectML/CUDA/CPU), TTS engines/voices and cached pipelines. "
            "Use when speak/convert_audio fail or the user asks whether the voice engine is ready. "
            "Проверка готовности движка: базовые модели, голоса, локальный сервер, GPU, TTS."
        ),
        "inputSchema": NO_ARGS_SCHEMA,
    },
    {
        "name": "convert_audio",
        "description": (
            "Convert a speech audio file (wav/mp3/flac/ogg/m4a) through an installed RVC voice and save the result as WAV or MP3. "
            "Runs locally: direct ONNX (DirectML GPU when available, else CPU) with fallback to a running local RVC server. "
            "The first call loads the model (6-20 s); later calls are faster. "
            "Omit pitch for automatic pitch matching to the voice's f0_median (recommended); pass pitch=0 to keep the source pitch. "
            "Конвертация аудиофайла голосом RVC: вход wav/mp3 -> выход wav/mp3, локально."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "input": {"type": "string", "description": "Path to the input audio file (wav/mp3/flac/ogg/m4a). Relative paths resolve against the VirtualLive root."},
                "voice": {"type": "string", "description": "Voice id from list_voices (e.g. \"rvc_voice\") or its display name. Omit to use the default voice."},
                "output": {"type": "string", "description": "Output file path (.wav/.mp3) or an existing directory. Default: <cache>/mcp/convert_<voice>_<timestamp>.wav"},
                "pitch": {"type": "number", "description": "Pitch shift in semitones (-24..24). Omit for automatic matching to the voice's f0_median (recommended); 0 keeps the source pitch."},
                "format": {"type": "string", "enum": ["wav", "mp3"], "description": "Output format. Default: inferred from the output extension, else wav."},
            },
            "required": ["input"],
            "additionalProperties": False,
        },
    },
    {
        "name": "speak",
        "description": (
            "Make the AI speak: synthesize the given text with a local TTS engine (Windows SAPI / macOS say / Linux espeak-ng), "
            "then convert it through an installed RVC voice (48 kHz) and save a WAV or MP3 file. "
            "Use this when the user asks to voice text, e.g. \"озвучь текст: Привет, как дела? голосом girl_1\" / \"say this in <voice>\". "
            "Russian and English are auto-detected for TTS voice choice. Omit pitch for automatic pitch matching to the voice "
            "(recommended); pass pitch=0 to keep the TTS pitch. Set play=true to also play the result on the default output device. "
            "The first call loads the voice model (6-20 s)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Text to speak (UTF-8). Max 3000 characters per call; empty text is rejected."},
                "voice": {"type": "string", "description": "Voice id from list_voices (e.g. \"rvc_voice\") or its display name. Omit to use the default voice."},
                "pitch": {"type": "number", "description": "Pitch shift in semitones (-24..24). Omit for automatic matching to the voice's f0_median (recommended); 0 keeps the TTS source pitch."},
                "output": {"type": "string", "description": "Output file path (.wav/.mp3) or an existing directory. Default: <cache>/mcp/speak_<voice>_<timestamp>.wav"},
                "format": {"type": "string", "enum": ["wav", "mp3"], "description": "Output format. Default: inferred from the output extension, else wav."},
                "play": {"type": "boolean", "description": "Also play the converted result on the default output device (non-blocking). Default false."},
                "rate": {"type": "number", "description": "TTS speaking rate, -10..10 (0 = normal). Default 0."},
                "tts_voice": {"type": "string", "description": "Explicit TTS voice name or prefix (e.g. \"Microsoft Irina\", \"Microsoft Zira Desktop\"). Omit to pick by text language."},
            },
            "required": ["text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "set_default_voice",
        "description": (
            "Set the default RVC voice in the VirtualLive registry (voice/voices/voices.json); used when speak/convert_audio "
            "omit 'voice' and by the app itself. Pass a voice id from list_voices. "
            "Назначить голос по умолчанию в реестре VirtualLive."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "voice": {"type": "string", "description": "Voice id from list_voices (e.g. \"rvc_voice\")."},
            },
            "required": ["voice"],
            "additionalProperties": False,
        },
    },
    {
        "name": "stop_playback",
        "description": (
            "Stop audio playback started by speak(play=true). "
            "Остановить воспроизведение, запущенное через speak(play=true)."
        ),
        "inputSchema": NO_ARGS_SCHEMA,
    },
]


# --------------------------------------------------------------------------- #
# tool result helpers + dispatch
# --------------------------------------------------------------------------- #
def _ok(summary: str, data: dict) -> dict:
    """MCP tool result: human summary + machine-readable JSON."""
    return {
        "content": [
            {"type": "text", "text": summary},
            {"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)},
        ],
        "isError": False,
    }


def _err_result(msg: str) -> dict:
    return {"content": [{"type": "text", "text": "❌ " + msg}], "isError": True}


def _run_tool(name: str, args: dict) -> dict:
    fn = TOOLS.get(name)
    if fn is None:
        raise RpcError(-32602, "Unknown tool: %r. Available: %s" % (name, ", ".join(TOOLS)))
    t0 = time.perf_counter()
    try:
        res = fn(args)
        _log("tool %s ok in %.2fs" % (name, time.perf_counter() - t0))
        return res
    except RpcError:
        raise
    except ToolFailure as exc:
        _log("tool %s failed in %.2fs: %s" % (name, time.perf_counter() - t0, exc))
        return _err_result(str(exc))
    except Exception as exc:  # noqa: BLE001
        tb = traceback.format_exc()
        _log("tool %s crashed in %.2fs: %s\n%s" % (name, time.perf_counter() - t0, exc, tb))
        return _err_result("Внутренняя ошибка %s: %s. Подробности — в stderr-логе MCP-сервера." % (type(exc).__name__, exc))


# --------------------------------------------------------------------------- #
# JSON-RPC / MCP stdio server
# --------------------------------------------------------------------------- #
class _Server:
    def __init__(self) -> None:
        self.proto_out = None
        self.write_lock = threading.Lock()
        self.initialized = False
        self.client_info = {}
        self.protocol = ""

    # ---- output ----
    def send(self, obj: dict) -> None:
        data = (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with self.write_lock:
            try:
                self.proto_out.write(data)
                self.proto_out.flush()
            except (BrokenPipeError, OSError) as exc:
                _log("stdout closed (%s); exiting" % exc)
                raise SystemExit(0)

    def send_result(self, rid, result) -> None:
        self.send({"jsonrpc": "2.0", "id": rid, "result": result})

    def send_error(self, rid, code: int, message: str, data=None) -> None:
        err = {"code": int(code), "message": str(message)}
        if data is not None:
            err["data"] = data
        self.send({"jsonrpc": "2.0", "id": rid, "error": err})

    # ---- request handlers ----
    def _initialize(self, params: dict) -> dict:
        req = str(params.get("protocolVersion") or "").strip()
        proto = req if req in SUPPORTED_PROTOCOLS else MCP_PROTOCOL_VERSION
        self.protocol = proto
        self.client_info = params.get("clientInfo") if isinstance(params.get("clientInfo"), dict) else {}
        _log("initialize from %s %s (requested protocol %r -> %r)" % (
            self.client_info.get("name") or "?", self.client_info.get("version") or "?", req, proto))
        return {
            "protocolVersion": proto,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": INSTRUCTIONS,
        }

    def _tools_call(self, params: dict) -> dict:
        name = params.get("name")
        if not isinstance(name, str) or not name.strip():
            raise RpcError(-32602, "tools/call: 'name' is required and must be a string")
        args = params.get("arguments")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            raise RpcError(-32602, "tools/call: 'arguments' must be an object")
        return _run_tool(name.strip(), args)

    def handle(self, msg) -> None:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            rid = msg.get("id") if isinstance(msg, dict) and "id" in msg else None
            self.send_error(rid, -32600, "Invalid Request")
            return
        method = msg["method"]
        has_id = "id" in msg
        rid = msg.get("id")
        params = msg.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            if has_id:
                self.send_error(rid, -32602, "Invalid params: expected an object")
            return
        if not has_id:
            # notifications: never reply
            if method == "notifications/initialized":
                self.initialized = True
                _log("client initialized (protocol %s)" % (self.protocol or "?"))
            elif method == "notifications/cancelled":
                _log("client cancelled a request: %s" % params.get("requestId"), "debug")
            else:
                _log("notification ignored: %s" % method, "debug")
            return
        try:
            if method == "initialize":
                self.send_result(rid, self._initialize(params))
            elif method == "ping":
                self.send_result(rid, {})
            elif method in ("notifications/initialized", "logging/setLevel"):
                # tolerate clients that send these as requests
                self.send_result(rid, {})
            elif method == "tools/list":
                self.send_result(rid, {"tools": TOOL_DEFS})
            elif method == "tools/call":
                result = self._tools_call(params)
                self.send_result(rid, result)
            else:
                raise RpcError(-32601, "Method not found: %s" % method)
        except RpcError as exc:
            _log("rpc error for %s: %s %s" % (method, exc.code, exc.message))
            self.send_error(rid, exc.code, exc.message, exc.data)
        except SystemExit:
            raise
        except Exception as exc:  # noqa: BLE001
            _log("internal error handling %s: %s\n%s" % (method, exc, traceback.format_exc()))
            self.send_error(rid, -32603, "Internal error: %s: %s" % (type(exc).__name__, exc))

    # ---- main loop ----
    def serve(self) -> int:
        # Keep a private handle on the real stdout for protocol frames and redirect
        # fd 1 (plus Python's sys.stdout) to stderr so no library print can corrupt it.
        try:
            sys.stdout.flush()
        except Exception:  # noqa: BLE001
            pass
        try:
            proto_fd = os.dup(1)
            os.dup2(2, 1)
            self.proto_out = os.fdopen(proto_fd, "wb", buffering=0)
        except Exception:  # noqa: BLE001 - fall back to Python-level redirection
            self.proto_out = sys.stdout.buffer
        sys.stdout = sys.stderr
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
        os.makedirs(OUT_DIR, exist_ok=True)
        _log("starting VirtualLive MCP %s (root=%s, voices=%s, models=%s)" % (SERVER_VERSION, ROOT, VOICES_DIR, MODELS_DIR))
        # Requests are handled SYNCHRONOUSLY on this thread (the one that reads
        # stdin).  On Windows, having any thread blocked in stdin.readline() while
        # another thread imports a C extension (numpy/onnxruntime/...) was observed
        # to deadlock that import indefinitely (the first tools/call just hung).
        # Keeping reading and importing in the same thread avoids it; MCP clients
        # issue requests sequentially anyway.  The only other thread is playback
        # (sounddevice is imported on this thread before it starts).
        stdin = sys.stdin.buffer
        try:
            while True:
                try:
                    raw = stdin.readline()
                except KeyboardInterrupt:
                    break
                if not raw:
                    break
                line = raw.decode("utf-8", "replace").strip().lstrip("\ufeff")
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception as exc:  # noqa: BLE001
                    _log("parse error: %s" % exc)
                    self.send_error(None, -32700, "Parse error: %s" % exc)
                    continue
                if isinstance(msg, list):
                    if not msg:
                        self.send_error(None, -32600, "Invalid Request")
                        continue
                    for item in msg:
                        self.handle(item)
                    continue
                self.handle(msg)
        except SystemExit:
            pass
        except (KeyboardInterrupt, BrokenPipeError):
            pass
        finally:
            _stop_playback()
            _log("server exiting")
        return 0


def _run_check() -> int:
    """--check: print voice_status JSON to stdout (no protocol mode) and exit."""
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    data = _tool_voice_status({})
    print(json.dumps(json.loads(data["content"][1]["text"]), ensure_ascii=False, indent=2))
    return 0


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--version" in argv or "-V" in argv:
        print("virtuallive-mcp %s" % SERVER_VERSION)
        return 0
    if "--check" in argv:
        return _run_check()
    if "--help" in argv or "-h" in argv:
        print(__doc__)
        return 0
    srv = _Server()
    return srv.serve()


if __name__ == "__main__":
    sys.exit(main())
