# -*- coding: utf-8 -*-
"""RVC v2 48 kHz streaming server (Colab T4 / any machine with the models).

Stateless HTTP chunk protocol (float32 little-endian mono):

  GET  /health
       -> {"ok":true, "ready":true, "sr_in":16000, "sr_out":48000,
           "ctx_samples":5120, "block_samples":8000, "fade_samples":480,
           "pitch":12.0, "index_rate":1.0, "voice":"rvc_voice", ...}

  GET  /voices
       -> {"ok":true, "current":"<id>", "default":"<id>",
           "voices":[{"id","name","base","epochs","f0_median","register",
                      "current":bool}, ...]}

  POST /voice?id=<id>
       switch the active voice at runtime (loads the new pipeline outside the
       conversion lock, then swaps it atomically).  -> {"ok":true,"voice":id,
       "name":...}; unknown id -> 404, bad request / load failure -> 400.

  POST /convert?ctx=5120&block=8000&fade=480
       body  : float32[ctx + block] @16 kHz  (context = last `ctx` input samples
               before the new block, then the new `block` samples)
       reply : float32[block + fade] @ 48 kHz = overlap (fade) + new block.
               The first `fade` samples overlap the previous block's last
               `fade` samples; the client crossfades them (equal-gain) and
               appends the new `block` samples.  For the very first block the
               overlap is simply discarded.
       If ctx/block/fade are omitted, the server defaults are used.

  POST /warmup  -> {"ok":true, "warmup_sec":...}

Modes:
  * Multi-voice:  --voices-dir <dir> [--voice <id>]
      valid voices = sub-folders of <dir> containing voice.onnx + index.npy;
      display names come from <dir>/voices.json when present, else the id.
      Start voice: --voice if valid, else registry "default", else first valid.
      Shared base models live in --models-dir (contentvec/rmvpe/mel_basis).
  * Legacy:       --voice-dir <dir> --models-dir <dir>
      exactly the old single-voice behaviour.

Run (Colab):
  python server_streaming.py --voices-dir /content/voices \
      --models-dir /content/cloud-pack/voice --voice rvc_voice --port 8765

Local:
  python server_streaming.py --voices-dir ..\\rvc-cloud\\voices \
      --models-dir ..\\cloud-pack\\voice --port 8766

The chunk size is fixed by --block/--context/--fade (seconds) and reported by
/health, so the client always agrees with the server.
"""
from __future__ import annotations

import argparse
import gc
import http.client
import json
import os
import re
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import numpy as np

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from rvc_onnx import (  # noqa: E402
    RVCConfig, RVCPipeline, SR16, SR48, CV_HOP, resample_audio, rms,
)

_REQUIRED_VOICE_FILES = ("voice.onnx", "index.npy")
_VOICE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")

STATE = {
    "pipe": None,
    "voice_id": "",
    "voice_name": "",
    "cfg": None,
    "voices_dir": None,
    "args": None,
    "lock": threading.Lock(),          # atomic swap of pipe/voice_id/cfg
    "convert_lock": threading.Lock(),  # serialises ONNX runs (GPU memory/safety)
    # Voice switching: one load at a time, latest selection wins.  /health never
    # takes these locks, so it answers while a voice is loading; it only reports
    # the "switching"/"switch_target"/"switch_phase" fields.
    "switch_cond": threading.Condition(),
    "switching": False,
    "switch_target": "",
    "switch_phase": "",
    "switch_want": "",                 # latest voice requested by the user
    "switch_error": "",
    "switch_started": 0.0,
    "switch_last_sec": 0.0,
    "voices": [],                      # cached _scan_voices() list (updated on switch)
    "ready": False,
    "stats": {"requests": 0, "errors": 0, "lat_ms": [], "chunk_sec": 0.0},
    "started": time.time(),
    # Optional face-swap service running in the same Colab T4 runtime.  The
    # server proxies /fs/* to it, so a single tunnel + single T4 serves both
    # the voice changer and AI Face Swap (auto-detected, no second T4).
    "fs_host": "127.0.0.1",
    "fs_port": 0,
    "fs": {"checked": 0.0, "installed": False, "loading": False, "ready": False,
           "loaded": False, "error": "", "providers": [], "rvc": None},
    "fs_lock": threading.Lock(),
}

FS_PROXY_TIMEOUT = 60.0


def _fs_probe() -> None:
    """Refresh STATE['fs'] from the co-located face-swap service (best effort)."""
    port = STATE.get("fs_port") or 0
    info = {"checked": time.time(), "installed": False, "loading": False,
            "ready": False, "loaded": False, "error": "", "providers": [], "rvc": None}
    if port:
        try:
            conn = http.client.HTTPConnection(STATE.get("fs_host") or "127.0.0.1", port, timeout=2.0)
            try:
                conn.request("GET", "/health")
                resp = conn.getresponse()
                raw = resp.read(65536)
                if resp.status == 200:
                    data = json.loads(raw.decode("utf-8", "replace"))
                    info.update({
                        "installed": True,
                        "loading": bool(data.get("loading")),
                        "ready": bool(data.get("ready") or data.get("loaded")),
                        "loaded": bool(data.get("loaded")),
                        "error": str(data.get("error") or ""),
                        "providers": data.get("providers") or [],
                        "rvc": data.get("rvc"),
                        "installed_pkg": bool(data.get("installed", True)),
                    })
            finally:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
        except Exception as exc:  # noqa: BLE001
            info["error"] = "fs_service недоступен: %s" % type(exc).__name__
    with STATE["fs_lock"]:
        STATE["fs"] = info


def _fs_monitor(stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            if not STATE.get("fs_port"):
                # Auto-detect the face-swap service appearing later in the same
                # runtime (e.g. started after the RVC server).
                try:
                    import socket as _socket
                    s = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
                    s.settimeout(0.4)
                    if s.connect_ex(("127.0.0.1", 8766)) == 0:
                        with STATE["fs_lock"]:
                            if not STATE.get("fs_port"):
                                STATE["fs_port"] = 8766
                                print("[server] face-swap service detected on 127.0.0.1:8766 — /fs/* enabled",
                                      flush=True)
                    s.close()
                except Exception:  # noqa: BLE001
                    pass
            _fs_probe()
        except Exception:  # noqa: BLE001
            pass
        stop.wait(3.0)


def _fs_available() -> bool:
    return bool(STATE.get("fs_port") or 0)


# --------------------------------------------------------------------------- #
# voice library helpers (self-contained; mirrors voices.py semantics)
# --------------------------------------------------------------------------- #
def _safe_voice_id(vid: str) -> bool:
    return bool(vid) and vid not in (".", "..") and bool(_VOICE_ID_RE.match(vid))


def _read_json(path: str) -> dict:
    try:
        # utf-8-sig: tolerate a BOM in user-edited/staged files (voices.json).
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _load_registry(voices_dir: str) -> dict:
    reg = _read_json(os.path.join(voices_dir, "voices.json"))
    reg.setdefault("default", "")
    if not isinstance(reg.get("voices"), list):
        reg["voices"] = []
    return reg


def _scan_voices(voices_dir: str) -> list[dict]:
    """Valid voices = sub-folders with voice.onnx + index.npy (sorted by id)."""
    if not voices_dir or not os.path.isdir(voices_dir):
        return []
    reg = _load_registry(voices_dir)
    by_id = {}
    for v in reg.get("voices", []):
        if isinstance(v, dict) and v.get("id"):
            by_id[v["id"]] = v
    out = []
    for name in sorted(os.listdir(voices_dir)):
        d = os.path.join(voices_dir, name)
        if not os.path.isdir(d) or not _safe_voice_id(name):
            continue
        if not all(os.path.isfile(os.path.join(d, f)) for f in _REQUIRED_VOICE_FILES):
            continue
        entry = by_id.get(name, {})
        meta = {}
        for fn in ("meta.json", "rvc.json"):
            meta.update(_read_json(os.path.join(d, fn)))
        out.append({
            "id": name,
            "name": entry.get("name") or name,
            "base": entry.get("base") or meta.get("base") or "",
            "epochs": entry.get("epochs") or meta.get("epochs") or meta.get("onnx_epoch") or 0,
            "f0_median": entry.get("f0_median") or meta.get("f0_median") or 0,
            "register": entry.get("register") or meta.get("register") or "",
        })
    return out


def _resolve_start_voice(args, voices: list[dict]) -> str:
    valid = [v["id"] for v in voices]
    want = (args.voice or os.environ.get("RVC_BOOT_VOICE") or "").strip()
    reg_default = _load_registry(args.voices_dir).get("default", "")
    if want and want != "default":
        if want in valid:
            return want
        print("[server] WARN: requested voice %r is not valid; falling back" % want, flush=True)
    if reg_default and reg_default in valid:
        return reg_default
    if valid:
        return valid[0]
    return ""


def _voice_meta_name(voices_dir: str, voice_id: str, voices: list[dict] | None = None) -> str:
    for v in (voices or []):
        if v["id"] == voice_id:
            return v.get("name") or voice_id
    return voice_id


def _build_cfg(args, voice_dir: str) -> RVCConfig:
    return RVCConfig(
        voice_dir=voice_dir,
        models_dir=args.models_dir,
        pitch=args.pitch,
        index_rate=args.index_rate,
        protect=args.protect,
        index_rows=args.index_rows,
        index_device=args.index_device,
        use_torch_index=not args.no_torch_index,
        threads=args.threads,
        verbose=True,
    )


def _load_pipeline(args, voice_dir: str, label: str = "",
                   phase: str = "load-voice") -> RVCPipeline:
    t0 = time.perf_counter()
    with STATE["switch_cond"]:
        STATE["switch_phase"] = phase
    pipe = RVCPipeline(_build_cfg(args, voice_dir))
    print("[server] pipeline ready in %.2fs | voice=%s providers=%s" %
          (time.perf_counter() - t0, label or voice_dir, pipe.voice_providers), flush=True)
    return pipe


def _round_samples(sec: float, sr: int, hop: int) -> int:
    return max(hop, int(round(sec * sr / hop)) * hop)


# --------------------------------------------------------------------------- #
# startup
# --------------------------------------------------------------------------- #
def configure(args) -> None:
    ctx = _round_samples(args.context, SR16, CV_HOP)     # multiple of 320 @16k
    block = _round_samples(args.block, SR16, CV_HOP)     # multiple of 320 @16k
    fade = _round_samples(args.fade, SR16, 160)          # multiple of 160 @16k
    fade = min(fade, ctx, block)

    STATE["args"] = args
    STATE["layout"] = {"ctx": ctx, "block": block, "fade": fade}

    if args.voices_dir:
        voices_dir = os.path.abspath(args.voices_dir)
        voices = _scan_voices(voices_dir)
        if not voices:
            raise SystemExit("no valid voices under %s (need <id>/voice.onnx + index.npy)" % voices_dir)
        vid = _resolve_start_voice(args, voices)
        STATE["voices_dir"] = voices_dir
        STATE["voices"] = voices
        vdir = os.path.join(voices_dir, vid)
        vname = _voice_meta_name(voices_dir, vid, voices)
        print("[server] voices-dir=%s | %d voice(s): %s | start=%s (%s) | threads=%s" %
              (voices_dir, len(voices), ", ".join(v["id"] for v in voices), vid, vname,
               args.threads or os.environ.get("RVC_THREADS", "auto")), flush=True)
        pipe = _load_pipeline(args, vdir, vid, phase="startup")
        STATE["voice_id"] = vid
        STATE["voice_name"] = vname
        STATE["cfg"] = _build_cfg(args, vdir)
        STATE["pipe"] = pipe
        STATE["ready"] = True
        return

    # legacy single-voice mode
    vdir = os.path.abspath(args.voice_dir)
    print("[server] loading models from %s ..." % vdir, flush=True)
    pipe = _load_pipeline(args, vdir, os.path.basename(vdir), phase="startup")
    STATE["voice_id"] = os.path.basename(vdir) or "voice"
    STATE["voice_name"] = STATE["voice_id"]
    STATE["cfg"] = _build_cfg(args, vdir)
    STATE["pipe"] = pipe
    STATE["ready"] = True


# --------------------------------------------------------------------------- #
# conversion / voice switching
# --------------------------------------------------------------------------- #
def process_chunk(body: bytes, ctx: int, block: int, fade: int) -> np.ndarray:
    """body: float32[ctx+block] @16k -> float32[block+fade] @48k."""
    x = np.frombuffer(body, dtype="<f4")
    need = ctx + block
    if x.size != need:
        raise ValueError("expected %d float32 samples (%d ctx + %d block), got %d" %
                         (need, ctx, block, x.size))
    x = np.ascontiguousarray(x, dtype=np.float32)
    ctx16 = x[:ctx]
    blk16 = x[ctx:ctx + block]
    # The pipeline is captured atomically under convert_lock; a concurrent
    # /voice swap waits for this chunk, so in-flight requests never break.
    with STATE["convert_lock"]:
        pipe: RVCPipeline = STATE["pipe"]
        # Live voice-quality parameters are applied per chunk, so the launcher
        # can change pitch / index_rate / protect without restarting anything.
        cfg = STATE["cfg"]
        if pipe is None or cfg is None:
            raise RuntimeError("server is switching voice; retry")
        kw = {"pitch_shift": cfg.pitch, "index_rate": cfg.index_rate, "protect": cfg.protect}
        seg = pipe.stream_chunk(ctx16, blk16, crossfade16=fade, **kw)
    seg = np.asarray(seg, dtype=np.float32).reshape(-1)
    want = (block + fade) * 3
    if seg.size < want:
        seg = np.pad(seg, (0, want - seg.size))
    return seg[:want]


def update_config(payload: dict) -> dict:
    """Live-update pitch / index_rate / protect (and index search on/off).

    Applied to the next chunk; no pipeline reload.  Values are clamped to sane
    ranges and written back to STATE["cfg"] (and STATE["args"] for persistence
    when a voice is switched later).
    """
    cfg = STATE["cfg"]
    if cfg is None:
        raise ValueError("server is not ready")
    pitch = float(payload.get("pitch", cfg.pitch))
    index_rate = float(payload.get("index_rate", cfg.index_rate))
    protect = float(payload.get("protect", cfg.protect))
    if not (-24.0 <= pitch <= 24.0):
        raise ValueError("pitch must be within -24..24 semitones")
    if not (0.0 <= index_rate <= 1.0):
        raise ValueError("index_rate must be within 0..1")
    if not (0.0 <= protect <= 0.5):
        raise ValueError("protect must be within 0..0.5")
    with STATE["convert_lock"]:
        with STATE["lock"]:
            cfg.pitch = pitch
            cfg.index_rate = index_rate
            cfg.protect = protect
            # the index searcher itself is only needed when index_rate > 0;
            # keep the loaded one (cheap), it is simply not blended at 0.
            if STATE["args"] is not None:
                STATE["args"].pitch = pitch
                STATE["args"].index_rate = index_rate
                STATE["args"].protect = protect
    print("[server] config: pitch=%.2f index_rate=%.2f protect=%.2f" % (pitch, index_rate, protect), flush=True)
    return {"ok": True, "pitch": pitch, "index_rate": index_rate, "protect": protect}


def switch_voice(vid: str) -> dict:
    """Load voice `vid` and swap it in.  Raises LookupError / ValueError.

    Concurrency: only ONE voice load runs at a time (``STATE["switch_cond"]``).
    A second POST /voice while a load is in progress does not start another
    model load (which would double GPU/RAM usage and risk OOM on a T4); it
    records the latest wanted voice and waits for the in-flight load.  If the
    in-flight load is already for the wanted voice, the caller just gets its
    result.  If several requests arrive, the last one wins and intermediate
    ones return ``{"ok": true, "superseded": true, ...}`` as soon as the
    server is on their voice — no selection is silently dropped.

    Loading runs UNDER ``convert_lock`` (old voice pauses for the 2–4 s load and
    /health keeps answering): DirectML must never run inference on two ONNX
    sessions at once — doing so crashed the GPU driver (access violation /
    DXGI_ERROR_DEVICE_REMOVED) when a voice switch warmed the new pipeline while
    the old voice was converting.  Pausing chunks during the load also keeps
    /health well under the 4 s watchdog timeout.
    """
    voices_dir = STATE["voices_dir"]
    args = STATE["args"]
    if not voices_dir:
        raise ValueError("multi-voice mode is disabled (server started with --voice-dir)")
    if not _safe_voice_id(vid):
        raise ValueError("invalid voice id: %r" % (vid,))
    t_req = time.perf_counter()
    with STATE["switch_cond"]:
        # already on this voice and not switching: fast path
        if not STATE["switching"] and STATE["voice_id"] == vid and STATE["pipe"] is not None:
            return {"ok": True, "voice": vid, "name": STATE["voice_name"],
                    "switch_sec": 0.0, "already": True}
        # wait for any in-flight load to finish before starting a new one
        while STATE["switching"]:
            STATE["switch_want"] = vid          # remember the latest selection
            STATE["switch_cond"].wait(timeout=1.0)
            if STATE["voice_id"] == vid and STATE["pipe"] is not None and not STATE["switching"]:
                return {"ok": True, "voice": vid, "name": STATE["voice_name"],
                        "switch_sec": round(time.perf_counter() - t_req, 2), "coalesced": True}
        # Become the loader.  If the current voice already matches (e.g. another
        # request finished the same load while we waited), return fast.
        if STATE["voice_id"] == vid and STATE["pipe"] is not None:
            return {"ok": True, "voice": vid, "name": STATE["voice_name"],
                    "switch_sec": round(time.perf_counter() - t_req, 2), "already": True}
        valid = {v["id"]: v for v in _scan_voices(voices_dir)}
        if vid not in valid:
            raise LookupError("voice not found: %r" % (vid,))
        STATE["switching"] = True
        STATE["switch_target"] = vid
        STATE["switch_phase"] = "queued"
        STATE["switch_want"] = vid
        STATE["switch_error"] = ""
        STATE["switch_started"] = time.time()
    vdir = os.path.join(voices_dir, vid)
    t0 = time.perf_counter()
    print("[server] switching voice -> %s ... (convert paused while loading; /health stays up)" % vid,
          flush=True)
    try:
        # 1) load + warm the new pipeline while holding convert_lock.
        #
        # Why hold convert_lock during the load?  Measured on this PC (DirectML,
        # 4 cores): ORT session creation for voice.onnx holds the Python GIL for
        # ~2 s.  With pipelined /convert requests running concurrently (the Rust
        # client sends 2 chunks in flight), the GIL/DML contention pushed a
        # /health probe past 4 s (one timeout in ~25 probes) -> the watchdog
        # could count failures during a switch.  Pausing conversion for the
        # 2-4 s load keeps /health well under the 4 s watchdog timeout; audio
        # simply resumes on the new voice when the swap is done.  /health does
        # NOT take convert_lock, so it still answers while the voice loads.
        with STATE["convert_lock"]:
            with STATE["switch_cond"]:
                STATE["switch_phase"] = "loading-voice"
            new_pipe = _load_pipeline(args, vdir, vid, phase="loading-voice")
            new_cfg = _build_cfg(args, vdir)
            new_name = valid[vid].get("name") or vid
            # warm the new voice before the swap: the first DirectML inference
            # compiles kernels, so the first chunk after the switch is fast.
            t_warm = time.perf_counter()
            with STATE["switch_cond"]:
                STATE["switch_phase"] = "warming"
            try:
                new_pipe.warmup(0.8)
            except Exception as exc:  # noqa: BLE001
                print("[server] WARN: warmup for %s failed: %r" % (vid, exc), flush=True)
            warm_sec = time.perf_counter() - t_warm
            with STATE["switch_cond"]:
                STATE["switch_phase"] = "swap"
            # 2) swap atomically (convert_lock is already held, so no chunk is
            # in flight and none can start between the swap and the release).
            with STATE["lock"]:
                old_pipe = STATE["pipe"]
                STATE["pipe"] = new_pipe
                STATE["cfg"] = new_cfg
                STATE["voice_id"] = vid
                STATE["voice_name"] = new_name
                STATE["voices"] = list(valid.values())
        # 3) free the old pipeline outside the locks
        try:
            if old_pipe is not None and hasattr(old_pipe, "release"):
                old_pipe.release()
        except Exception:  # noqa: BLE001
            pass
        del old_pipe
        gc.collect()
        try:
            import torch  # noqa: F401
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:  # noqa: BLE001
            pass
        dt = time.perf_counter() - t0
        with STATE["switch_cond"]:
            STATE["switching"] = False
            STATE["switch_phase"] = ""
            STATE["switch_last_sec"] = round(dt, 2)
            want = STATE["switch_want"]
            STATE["switch_cond"].notify_all()
        print("[server] switched voice -> %s in %.2fs (warmup %.2fs)" % (vid, dt, warm_sec), flush=True)
        return {"ok": True, "voice": vid, "name": new_name, "switch_sec": round(dt, 2),
                "warmup_sec": round(warm_sec, 2), "providers": new_pipe.voice_providers,
                "wanted": want}
    except Exception as exc:
        dt = time.perf_counter() - t0
        with STATE["switch_cond"]:
            STATE["switching"] = False
            STATE["switch_phase"] = ""
            STATE["switch_error"] = "%s: %s" % (type(exc).__name__, exc)
            STATE["switch_last_sec"] = round(dt, 2)
            STATE["switch_cond"].notify_all()
        print("[server] voice switch -> %s FAILED after %.2fs: %s: %s" %
              (vid, dt, type(exc).__name__, exc), flush=True)
        if isinstance(exc, (LookupError, ValueError)):
            raise
        raise RuntimeError("voice switch failed: %s: %s" % (type(exc).__name__, exc)) from exc


def _health_payload() -> dict:
    st = STATE["stats"]
    lat = st["lat_ms"][-50:]
    pipe = STATE["pipe"]
    cfg = STATE["cfg"]
    # Snapshot the switch state without taking convert_lock / switch_cond
    # (health must never wait on a model load).  Plain attribute reads are
    # atomic in CPython.
    switching = bool(STATE["switching"])
    switch_target = STATE["switch_target"] if switching else ""
    switch_phase = STATE["switch_phase"] if switching else ""
    voices_dir = STATE["voices_dir"]
    if voices_dir:
        n_voices = len(STATE.get("voices") or []) or len(_scan_voices(voices_dir))
    else:
        n_voices = 1 if STATE["voice_id"] else 0
    return {
        "ok": True,
        "ready": bool(STATE["ready"]),
        "switching": switching,
        "switch_target": switch_target,
        "switch_phase": switch_phase,
        "switch_last_sec": STATE.get("switch_last_sec", 0.0),
        "switch_error": STATE.get("switch_error", "") if not switching else "",
        "voice_loading": switching,
        "sr_in": SR16,
        "sr_out": SR48,
        "ctx_samples": STATE["layout"]["ctx"],
        "block_samples": STATE["layout"]["block"],
        "fade_samples": STATE["layout"]["fade"],
        "block_sec": STATE["layout"]["block"] / SR16,
        "pitch": cfg.pitch if cfg else 0.0,
        "index_rate": cfg.index_rate if cfg else 0.0,
        "protect": cfg.protect if cfg else 0.0,
        "index_rows": (pipe.index.n_rows if pipe and pipe.index else 0),
        "index_device": (pipe.index.device if pipe and pipe.index else "none"),
        "providers": pipe.voice_providers if pipe else [],
        "threads": getattr(pipe.cfg, "threads", 0) if pipe else 0,
        "voice": STATE["voice_id"],
        "voice_name": STATE["voice_name"],
        "voices": n_voices,
        "requests": st["requests"],
        "errors": st["errors"],
        "infer_ms_avg": (sum(lat) / len(lat)) if lat else 0.0,
        "infer_ms_p95": (float(np.percentile(lat, 95)) if lat else 0.0),
        "uptime_sec": time.time() - STATE["started"],
        "fs_attached": _fs_available(),
        "fs": {k: v for k, v in (STATE.get("fs") or {}).items() if k != "checked"} if _fs_available() else None,
    }


def _voices_payload() -> dict:
    voices_dir = STATE["voices_dir"]
    cur = STATE["voice_id"]
    if voices_dir:
        voices = _scan_voices(voices_dir)
        default = _load_registry(voices_dir).get("default", "")
        ids = [v["id"] for v in voices]
        if default not in ids:
            default = ids[0] if ids else ""
        out = [{
            "id": v["id"],
            "name": v["name"],
            "base": v["base"],
            "epochs": v["epochs"],
            "f0_median": v["f0_median"],
            "register": v["register"],
            "current": v["id"] == cur,
        } for v in voices]
        return {"ok": True, "current": cur, "default": default, "voices": out}
    return {
        "ok": True,
        "current": cur,
        "default": cur,
        "voices": [{
            "id": cur,
            "name": STATE["voice_name"] or cur,
            "base": "",
            "epochs": 0,
            "f0_median": 0,
            "register": "",
            "current": True,
        }] if cur else [],
    }


# --------------------------------------------------------------------------- #
# HTTP handler
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "RVCStream/1.0"

    def log_message(self, fmt, *args):
        pass  # keep Colab output clean; we print our own timings

    # ---------------- helpers ----------------
    def _json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _bytes(self, data: bytes, code=200):
        self.send_response(code)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _layout(self, query):
        lay = STATE["layout"]
        ctx = int(query.get("ctx", [lay["ctx"]])[0])
        block = int(query.get("block", [lay["block"]])[0])
        fade = int(query.get("fade", [lay["fade"]])[0])
        return ctx, block, fade

    # ---------------- face-swap proxy (same runtime, /fs/*) ----------------
    def _proxy_fs(self, method: str, parsed) -> bool:
        """Proxy /fs/<path> to the co-located face-swap service.

        Returns True when the request was handled (even if the upstream
        service is not available: a JSON 503 is sent in that case).
        """
        port = STATE.get("fs_port") or 0
        path = parsed.path or "/fs"
        sub = path[len("/fs"):] if path.startswith("/fs") else path
        if not sub.startswith("/"):
            sub = "/" + sub
        target = sub + (("?" + parsed.query) if parsed.query else "")
        if not port:
            self._json({"ok": False, "error": "face-swap сервис не подключён к этому серверу",
                        "installed": False}, 503)
            return True
        timeout = FS_PROXY_TIMEOUT
        if sub.startswith("/upload") or sub.startswith("/download"):
            timeout = 900.0
        elif sub.startswith("/job"):
            timeout = 120.0
        length = 0
        if method == "POST":
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
            except ValueError:
                length = 0
        conn = None
        try:
            conn = http.client.HTTPConnection(STATE.get("fs_host") or "127.0.0.1", port, timeout=timeout)
            headers = {}
            ctype = self.headers.get("Content-Type")
            if ctype:
                headers["Content-Type"] = ctype
            if method == "POST":
                headers["Content-Length"] = str(length)
            conn.request(method, target, headers=headers)
            if method == "POST":
                remaining = length
                chunk = 1 << 20
                while remaining > 0:
                    data = self.rfile.read(min(chunk, remaining))
                    if not data:
                        break
                    conn.send(data)
                    remaining -= len(data)
            resp = conn.getresponse()
            status = resp.status
            rlen = resp.getheader("Content-Length")
            ctype_out = resp.getheader("Content-Type") or "application/json; charset=utf-8"
            self.send_response(status)
            self.send_header("Content-Type", ctype_out)
            if rlen is not None:
                self.send_header("Content-Length", rlen)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                while True:
                    data = resp.read(1 << 20)
                    if not data:
                        break
                    self.wfile.write(data)
            else:
                # Unknown length (e.g. streamed JSON): read fully, then send.
                body = resp.read()
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001
            try:
                self._json({"ok": False, "error": "fs proxy: %s: %s" % (type(exc).__name__, exc)}, 502)
            except Exception:  # noqa: BLE001
                pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
        return True

    # ---------------- GET ----------------
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/fs" or path.startswith("/fs/"):
            self._proxy_fs("GET", parsed)
            return
        if path in ("/health", "/"):
            self._json(_health_payload())
            return
        if path == "/voices":
            self._json(_voices_payload())
            return
        self._json({"ok": False, "error": "not found", "path": path}, 404)

    # ---------------- POST ----------------
    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path.startswith("/fs/"):
            self._proxy_fs("POST", parsed)
            return
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if path == "/config":
                if not STATE["ready"]:
                    self._json({"ok": False, "error": "not ready"}, 503)
                    return
                body = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    payload = json.loads(body.decode("utf-8") or "{}")
                    if not isinstance(payload, dict):
                        raise ValueError("expected a JSON object")
                except Exception as exc:  # noqa: BLE001
                    self._json({"ok": False, "error": "bad JSON: %s" % exc}, 400)
                    return
                try:
                    res = update_config(payload)
                except ValueError as exc:
                    self._json({"ok": False, "error": str(exc)}, 400)
                    return
                self._json(res)
                return

            if path == "/warmup":
                if not STATE["ready"]:
                    self._json({"ok": False, "error": "not ready"}, 503)
                    return
                t0 = time.perf_counter()
                with STATE["convert_lock"]:
                    STATE["pipe"].warmup(0.8)
                self._json({"ok": True, "warmup_sec": time.perf_counter() - t0})
                return

            if path == "/voice":
                body = self.rfile.read(length) if length > 0 else b""
                query = parse_qs(parsed.query)
                vid = (query.get("id", [""])[0] or "").strip()
                if not vid and body:
                    # accept {"id": "..."} or form-encoded id=... as a convenience
                    try:
                        obj = json.loads(body.decode("utf-8"))
                        if isinstance(obj, dict):
                            vid = str(obj.get("id") or "").strip()
                    except Exception:  # noqa: BLE001
                        for pair in body.decode("utf-8", "replace").split("&"):
                            if pair.startswith("id="):
                                vid = pair[3:].strip()
                if not vid:
                    self._json({"ok": False, "error": "missing ?id=<voice>"}, 400)
                    return
                if not _safe_voice_id(vid):
                    self._json({"ok": False, "error": "invalid voice id: %r" % (vid,)}, 400)
                    return
                if not STATE["voices_dir"]:
                    if vid == STATE["voice_id"]:
                        self._json({"ok": True, "voice": vid, "name": STATE["voice_name"]})
                    else:
                        self._json({"ok": False, "error": "multi-voice mode is disabled (start with --voices-dir)"}, 400)
                    return
                try:
                    res = switch_voice(vid)
                except LookupError as exc:
                    self._json({"ok": False, "error": str(exc)}, 404)
                    return
                except ValueError as exc:
                    self._json({"ok": False, "error": str(exc)}, 400)
                    return
                except Exception as exc:  # noqa: BLE001
                    traceback.print_exc()
                    self._json({"ok": False, "error": "voice switch failed: %s: %s" % (type(exc).__name__, exc)}, 500)
                    return
                self._json(res)
                return

            body = self.rfile.read(length) if length > 0 else b""
            if path != "/convert":
                self._json({"ok": False, "error": "not found", "path": path}, 404)
                return
            if not STATE["ready"]:
                self._json({"ok": False, "error": "not ready"}, 503)
                return
            query = parse_qs(parsed.query)
            ctx, block, fade = self._layout(query)
            t0 = time.perf_counter()
            out = process_chunk(body, ctx, block, fade)
            dt = time.perf_counter() - t0
            st = STATE["stats"]
            st["requests"] += 1
            st["lat_ms"].append(dt * 1000.0)
            if len(st["lat_ms"]) > 200:
                del st["lat_ms"][:-200]
            chunk_sec = block / SR16
            if st["requests"] <= 5 or st["requests"] % 20 == 0:
                print("[convert] #%d voice=%s chunk=%.2fs ctx=%.2fs -> %.0f ms (%.2fx realtime) in_rms=%.4f out_rms=%.4f" %
                      (st["requests"], STATE["voice_id"], chunk_sec, ctx / SR16, dt * 1000.0, dt / chunk_sec,
                       rms(np.frombuffer(body, dtype="<f4")), rms(out)), flush=True)
            self._bytes(np.ascontiguousarray(out, dtype="<f4").tobytes())
        except ValueError as exc:
            STATE["stats"]["errors"] += 1
            self._json({"ok": False, "error": str(exc)}, 400)
        except Exception as exc:  # pragma: no cover
            STATE["stats"]["errors"] += 1
            traceback.print_exc()
            self._json({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}, 500)


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="RVC v2 streaming server (HTTP, multi-voice)")
    ap.add_argument("--host", default=os.environ.get("RVC_HOST", "127.0.0.1"),
                    help="bind address (default loopback; the SSH tunnel and local "
                         "clients use 127.0.0.1; set --host 0.0.0.0 only for a "
                         "deliberate LAN server)")
    ap.add_argument("--port", type=int, default=int(os.environ.get("RVC_PORT", "8765")))
    # legacy single-voice mode
    ap.add_argument("--voice-dir", default=os.environ.get("RVC_VOICE_DIR", os.path.join(_HERE, "voice")),
                    help="legacy single-voice dir (ignored when --voices-dir is set)")
    # multi-voice mode
    ap.add_argument("--voices-dir", default=os.environ.get("RVC_VOICES_DIR", ""),
                    help="dir with <id>/{voice.onnx,index.npy,...} and voices.json")
    ap.add_argument("--voice", default=os.environ.get("RVC_BOOT_VOICE", ""),
                    help="starting voice id (voices-dir mode); 'default' = registry default")
    ap.add_argument("--models-dir", default=os.environ.get("RVC_MODELS_DIR", os.path.join(_HERE, "models")))
    ap.add_argument("--pitch", type=float, default=12.0,
                    help="semitones; +12 is the standard calibration for this voice (user ~110-120 Hz -> target 248.8 Hz)")
    ap.add_argument("--index-rate", type=float, default=1.0)
    ap.add_argument("--protect", type=float, default=0.33)
    ap.add_argument("--index-rows", type=int, default=None, help="cap rows for the feature index (default: all)")
    ap.add_argument("--index-device", default="auto", choices=["auto", "cuda", "cpu"])
    ap.add_argument("--no-torch-index", action="store_true", help="force numpy CPU index search")
    ap.add_argument("--threads", type=int, default=0, help="onnxruntime intra-op threads (0 = default)")
    ap.add_argument("--block", type=float, default=float(os.environ.get("RVC_BLOCK", "0.5")),
                    help="new audio per chunk, seconds (default 0.5)")
    ap.add_argument("--context", type=float, default=float(os.environ.get("RVC_CONTEXT", "0.32")),
                    help="left context included with each chunk, seconds (default 0.32)")
    ap.add_argument("--fade", type=float, default=float(os.environ.get("RVC_FADE", "0.03")),
                    help="overlap crossfade, seconds (default 0.03)")
    ap.add_argument("--warmup", type=int, default=1, help="1 = run a dummy chunk at startup")
    ap.add_argument("--fs-port", type=int, default=int(os.environ.get("RVC_FS_PORT", "0")),
                    help="port of the co-located face-swap service on 127.0.0.1 (0 = auto-detect 8766)")
    ap.add_argument("--fs-host", default=os.environ.get("RVC_FS_HOST", "127.0.0.1"))
    args = ap.parse_args(argv)

    # Auto-detect a face-swap service in the same runtime (started by
    # fs_bootstrap.py).  When present, /fs/* is proxied to it: one T4 and one
    # tunnel serve both the voice changer and AI Face Swap.
    fs_port = int(args.fs_port or 0)
    if not fs_port:
        try:
            import socket as _socket
            for cand in (8766,):
                s = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
                s.settimeout(0.4)
                if s.connect_ex(("127.0.0.1", cand)) == 0:
                    fs_port = cand
                s.close()
                if fs_port:
                    break
        except Exception:  # noqa: BLE001
            fs_port = 0
    STATE["fs_host"] = args.fs_host or "127.0.0.1"
    STATE["fs_port"] = fs_port
    if fs_port:
        print("[server] face-swap service detected on %s:%d — /fs/* will be proxied (shared T4)" %
              (STATE["fs_host"], fs_port), flush=True)
    else:
        print("[server] face-swap service not started yet — watching 127.0.0.1:8766 in the background", flush=True)
    _fs_probe()
    _fs_stop = threading.Event()
    threading.Thread(target=_fs_monitor, args=(_fs_stop,), name="fs-monitor", daemon=True).start()

    configure(args)
    lay = STATE["layout"]
    print("[server] layout: block=%.2fs (%d) context=%.2fs (%d) fade=%.2fs (%d) | sr %d -> %d" %
          (lay["block"] / SR16, lay["block"], lay["ctx"] / SR16, lay["ctx"], lay["fade"] / SR16, lay["fade"],
           SR16, SR48), flush=True)
    print("[server] active voice: %s (%s)" % (STATE["voice_id"], STATE["voice_name"]), flush=True)
    if args.warmup:
        t0 = time.perf_counter()
        with STATE["convert_lock"]:
            STATE["pipe"].warmup(0.8)
        print("[server] warmup done in %.2fs" % (time.perf_counter() - t0), flush=True)
    else:
        print("[server] warmup skipped (--warmup 0)", flush=True)

    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.daemon_threads = True
    print("[server] listening on http://%s:%d  (GET /health, /voices; POST /convert, /voice, /warmup)" %
          (args.host, args.port), flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("[server] stopping", flush=True)
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
