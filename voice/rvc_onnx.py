# -*- coding: utf-8 -*-
"""Offline / streaming RVC v2 48 kHz ONNX inference pipeline.

Models (standard RVC v2 "titan_medium", 48 kHz, 768-dim ContentVec features):

  contentvec.onnx : audio[1, n] f32 @16k                  -> feats[1, Tcv, 768]
  rmvpe.onnx      : mel[1, 128, t] f32 (16k, hop 160)     -> salience[1, t, 360]
  voice.onnx      : feats[1, T, 768] f32, p_len[1] i64,
                    pitch[1, T] i64, pitchf[1, T] f32,
                    sid[1] i64, head[] i64               -> audio[n] f32 @48k
  index.npy       : (N, 768) fp16 raw ContentVec features  (RVC faiss index, L2)

Contract notes (verified against the shipped files):
  * ContentVec runs at 50 fps (hop 320 @16k, conv front-end 400 samples).
    The voice model runs at 100 fps: features are duplicated x2 (nearest).
  * voice.onnx emits 480 samples @48k per model frame (hop = 768 @48k -> 160 @16k).
    Output length = T * 480 = 3 * (T * 160) samples @48k.
  * `head` is a frame offset: the model runs frames [head, T) and returns
    (T - head) * 480 samples. head = 0 is the normal full run; the streaming
    server uses it only as a safety knob (not needed for normal operation).
  * `sid` is 0 for this single-speaker voice (the embedding table has 1 entry).
  * RMVPE needs log-mel frames padded to a multiple of 32 (then trimmed back);
    mel = log(max(mel_basis @ |STFT(x, 1024, hop 160, hann, center)|, 1e-5)).
    mel_basis.npy is exactly librosa's HTK mel(16000, 1024, 128, 30..8000).
  * Pitch grid: RMVPE frame j is centred at 16k sample j*160, i.e. it lines up
    with voice-model frame j (100 fps).  For a chunk that starts at its own
    audio start, pitch frames are taken from the beginning (first T frames).
    Note: ContentVec frame k is centred ~k*320+200, so the model output leads
    the input by ~180 samples @16k (~3.8 ms @48k); see STREAM_LEAD_16K.
  * Index retrieval: raw L2 squared distance in ContentVec space, k=8 with
    weights (1/d^2)^2, as in RVC's faiss IndexFlatL2 pipeline.  Rows are raw
    (not normalised).  `index_rate` blends retrieved features with source
    features at 50 fps; `protect` blends retrieved features back toward raw
    features on unvoiced frames (< 0.5 enables; 0.33 default).

Only numpy + scipy + soundfile + onnxruntime are required.  If torch with CUDA
is available, index search runs on the GPU (used on Colab T4); otherwise it
runs on CPU with numpy (fine for offline, slower for realtime).

CLI:
  python rvc_onnx.py --input my.wav --output out.wav
  python rvc_onnx.py --input my.wav --output out.wav --pitch 0 --index-rate 0.5
  python rvc_onnx.py --bench
  python rvc_onnx.py --simulate-stream --input my.wav
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from dataclasses import dataclass, field

import numpy as np
import soundfile as sf
from scipy.signal import resample_poly, windows

SR16 = 16000
SR48 = 48000
HOP16 = 160                 # voice model frame hop @16k (100 fps)
HOP48 = 480                 # voice model frame hop @48k
CV_HOP = 320                # ContentVec frame hop @16k (50 fps)
CV_UPSAMPLE = 2
F0_MIN, F0_MAX = 50.0, 1100.0
F0_MEL_MIN = 1127.0 * np.log(1.0 + F0_MIN / 700.0)
F0_MEL_MAX = 1127.0 * np.log(1.0 + F0_MAX / 700.0)
RMVPE_THRED = 0.03
CENTS_MAPPING = 20.0 * np.arange(360) + 1997.3794084376191   # padded by 4 below
STREAM_LEAD_16K = 0         # streaming output is sliced at the block boundary; no extra lead

# Default model locations.  Overridden by CLI flags / env vars.
_PKG_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_VOICE_DIR = os.environ.get("RVC_VOICE_DIR", os.path.join(_PKG_DIR, "voice"))
DEFAULT_MODELS_DIR = os.environ.get("RVC_MODELS_DIR", os.path.join(_PKG_DIR, "models"))


# --------------------------------------------------------------------------- #
# small DSP helpers (numpy/scipy only)
# --------------------------------------------------------------------------- #
def resample_audio(x: np.ndarray, sr_in: int, sr_out: int) -> np.ndarray:
    """Band-limited polyphase resampling, float32 mono."""
    x = np.asarray(x, dtype=np.float32).reshape(-1)
    if sr_in == sr_out or x.size == 0:
        return x.copy()
    g = np.gcd(int(sr_in), int(sr_out))
    up, down = int(sr_out // g), int(sr_in // g)
    y = resample_poly(x, up, down).astype(np.float32)
    return y


def rms(x: np.ndarray) -> float:
    x = np.asarray(x, dtype=np.float64)
    return float(np.sqrt(np.mean(x * x))) if x.size else 0.0


def spectral_centroid(x: np.ndarray, sr: int, n_fft: int = 2048, hop: int = 512) -> float:
    """Energy-weighted mean spectral centroid in Hz (interpretable timbre proxy)."""
    x = np.asarray(x, dtype=np.float64).reshape(-1)
    if x.size < n_fft:
        x = np.pad(x, (0, n_fft - x.size))
    win = windows.hann(n_fft, sym=False)
    n_frames = 1 + (x.size - n_fft) // hop
    idx = np.arange(n_fft)[None, :] + hop * np.arange(n_frames)[:, None]
    spec = np.abs(np.fft.rfft(x[idx] * win[None, :], n=n_fft, axis=1)) ** 2
    freqs = np.fft.rfftfreq(n_fft, 1.0 / sr)
    energy = spec.sum(axis=1)
    keep = energy > (energy.max() * 1e-3 + 1e-12)
    if not keep.any():
        return 0.0
    cent = (spec[keep] * freqs[None, :]).sum(axis=1) / spec[keep].sum(axis=1)
    w = energy[keep]
    return float((cent * w).sum() / w.sum())


def _stft_magnitude(x: np.ndarray, n_fft: int = 1024, hop: int = 160) -> np.ndarray:
    """|STFT| with torch.stft(center=True, pad_mode='reflect', hann) semantics.

    Matches torch.stft(x, 1024, hop_length=160, win_length=1024,
                       window=hann_window(1024), center=True) which is what
                       RMVPE's MelSpectrogram uses.
    """
    x = np.asarray(x, dtype=np.float32).reshape(-1)
    if x.size == 0:
        return np.zeros((n_fft // 2 + 1, 0), dtype=np.float32)
    if x.size < n_fft:
        x = np.pad(x, (0, n_fft - x.size), mode="constant")
    pad = n_fft // 2
    padded = np.pad(x, (pad, pad), mode="reflect")
    win = windows.hann(n_fft, sym=False).astype(np.float32)  # periodic, like torch
    n_frames = 1 + (padded.size - n_fft) // hop
    frames = np.lib.stride_tricks.sliding_window_view(padded, n_fft)[::hop][:n_frames]
    spec = np.fft.rfft(frames * win[None, :], n=n_fft, axis=1)
    return np.abs(spec).T.astype(np.float32)  # (n_fft//2+1, n_frames)


def f0_to_coarse_pitch(f0: np.ndarray) -> np.ndarray:
    """RVC pitch quantisation: Hz -> 1..255 integer bins (f0_min 50, f0_max 1100)."""
    f0 = np.asarray(f0, dtype=np.float64)
    f0_mel = 1127.0 * np.log(1.0 + f0 / 700.0)
    f0_mel[f0_mel > 0] = (f0_mel[f0_mel > 0] - F0_MEL_MIN) * 254.0 / (F0_MEL_MAX - F0_MEL_MIN) + 1
    f0_mel[f0_mel <= 1] = 1
    f0_mel[f0_mel > 255] = 255
    return np.rint(f0_mel).astype(np.int64)


# --------------------------------------------------------------------------- #
# ONNX Runtime session helpers (providers / threads)
# --------------------------------------------------------------------------- #
_PROVIDER_ORDER = ("CUDAExecutionProvider", "DmlExecutionProvider",
                   "CoreMLExecutionProvider", "CPUExecutionProvider")
_BASE_CACHE: dict = {}
_BASE_CACHE_LOCK = threading.Lock()
_BASE_CACHE_MAX = 2


def _provider_token(p) -> str:
    return p[0] if isinstance(p, (tuple, list)) else str(p)


def _file_sig(path: str) -> tuple:
    try:
        st = os.stat(path)
        return (os.path.abspath(path), int(st.st_size), int(st.st_mtime_ns))
    except OSError:
        return (os.path.abspath(path), 0, 0)


def _resolve_providers(providers=None) -> list:
    """Pick ONNX Runtime providers: explicit > env > auto (CUDA->DML->CoreML->CPU).

    ``RVC_PROVIDERS`` (comma separated, e.g. ``DmlExecutionProvider,CPUExecutionProvider``)
    and ``RVC_DEVICE`` (``auto|cuda|dml|directml|coreml|cpu``) let the user force a
    backend without code changes.  Explicit ``providers`` (tests/CLI) always win.
    """
    import onnxruntime as ort

    def norm(items):
        out = []
        for p in items:
            name = _provider_token(p).strip()
            if not name:
                continue
            if name in ("DmlExecutionProvider", "CUDAExecutionProvider"):
                out.append((name, {}))
            else:
                out.append(name)
        if not any(_provider_token(p) == "CPUExecutionProvider" for p in out):
            out.append("CPUExecutionProvider")
        return out

    if providers:
        return norm(providers)
    env_prov = os.environ.get("RVC_PROVIDERS", "").strip()
    if env_prov:
        return norm(env_prov.split(","))
    want = os.environ.get("RVC_DEVICE", "").strip().lower()
    avail = list(ort.get_available_providers())
    if want in ("cpu", "dml", "directml", "cuda", "coreml"):
        name = {"dml": "DmlExecutionProvider", "directml": "DmlExecutionProvider",
                "cuda": "CUDAExecutionProvider", "coreml": "CoreMLExecutionProvider",
                "cpu": "CPUExecutionProvider"}[want]
        if name in avail or name == "CPUExecutionProvider":
            return norm([name])
        # requested backend unavailable -> auto fallback below
    for name in _PROVIDER_ORDER:
        if name in avail:
            return norm([name])
    return ["CPUExecutionProvider"]


def _resolve_threads(threads: int = 0) -> int:
    """intra-op threads: explicit > RVC_THREADS env > min(cpu_count, 8)."""
    n = int(threads or 0)
    if n <= 0:
        try:
            n = int(os.environ.get("RVC_THREADS", "0") or 0)
        except ValueError:
            n = 0
    if n <= 0:
        n = min(os.cpu_count() or 1, 8)
    return max(1, min(n, 32))


def make_session_options(threads: int = 0):
    """Low-latency ORT SessionOptions shared by all RVC models.

    * ORT_ENABLE_ALL: constant folding / layout / fusions (default in ORT is
      already ALL, set explicitly so it does not depend on ORT defaults).
    * ORT_SEQUENTIAL: no inter-op worker pool (shorter latency per small model).
    * intra-op threads: bounded so RVC does not oversubscribe CPU alongside the
      audio callback / Rust client on a 4-core PC.
    """
    import onnxruntime as ort

    so = ort.SessionOptions()
    so.log_severity_level = 3
    so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    try:
        so.intra_op_num_threads = _resolve_threads(threads)
        so.inter_op_num_threads = 1
    except Exception:  # noqa: BLE001
        pass
    return so


def _create_session(model_path: str, providers: list, threads: int = 0):
    """Create an InferenceSession, falling back to CPU if the GPU EP fails.

    CUDA/DML can fail at session creation (missing cuDNN/DirectX device, OOM).
    Falling back keeps the voice working instead of crashing the server; the
    actually used providers are logged by the caller.
    """
    import onnxruntime as ort

    opts = make_session_options(threads)
    try:
        return ort.InferenceSession(model_path, sess_options=opts, providers=providers)
    except Exception as exc:  # noqa: BLE001
        if all(_provider_token(p) == "CPUExecutionProvider" for p in providers):
            raise
        print("[rvc] WARN: providers %s failed (%s: %s) — falling back to CPU" %
              ([_provider_token(p) for p in providers], type(exc).__name__, str(exc)[:200]), flush=True)
        return ort.InferenceSession(model_path, sess_options=opts, providers=["CPUExecutionProvider"])


def _base_cache_get(key):
    """Return a cached shared base session (rmvpe/contentvec) or None.

    Voice switching reloads only the voice model: contentvec/rmvpe are the same
    files for every voice and building their GPU sessions costs several seconds
    on DirectML.  The cache key includes the file size/mtime, the provider list
    and the thread count, so changing any of them rebuilds the session.
    """
    with _BASE_CACHE_LOCK:
        obj = _BASE_CACHE.get(key)
        if obj is not None:
            _BASE_CACHE[key] = _BASE_CACHE.pop(key)  # LRU: move to end
        return obj


def _base_cache_put(key, obj) -> None:
    with _BASE_CACHE_LOCK:
        _BASE_CACHE[key] = obj
        while len(_BASE_CACHE) > _BASE_CACHE_MAX:
            _BASE_CACHE.pop(next(iter(_BASE_CACHE)))


# --------------------------------------------------------------------------- #
# RMVPE (ONNX) pitch extractor
# --------------------------------------------------------------------------- #
class RMVPEOnnx:
    def __init__(self, model_path: str, mel_basis_path: str, providers=None, threads: int = 0):
        prov = providers or ["CPUExecutionProvider"]
        key = ("rmvpe", _file_sig(model_path), _file_sig(mel_basis_path),
               tuple(_provider_token(p) for p in prov), _resolve_threads(threads))
        cached = _base_cache_get(key)
        if cached is not None:
            self.__dict__.update(cached.__dict__)
            return
        self.sess = _create_session(model_path, prov, threads)
        self.mel_basis = np.load(mel_basis_path).astype(np.float32)  # (128, 513)
        self.cents = np.pad(CENTS_MAPPING, (4, 4))
        self.providers = self.sess.get_providers()
        _base_cache_put(key, self)

    def _log_mel(self, x16: np.ndarray) -> np.ndarray:
        mag = _stft_magnitude(x16, 1024, HOP16)           # (513, t)
        mel = self.mel_basis @ mag                         # (128, t)
        return np.log(np.maximum(mel, 1e-5)).astype(np.float32)

    def f0(self, x16: np.ndarray, thred: float = RMVPE_THRED) -> np.ndarray:
        """F0 in Hz at 100 fps (hop 160 @16k); 0 = unvoiced."""
        mel = self._log_mel(x16)
        n_frames = mel.shape[1]
        pad = 32 * ((n_frames - 1) // 32 + 1) - n_frames
        if pad > 0:
            mel = np.pad(mel, ((0, 0), (0, pad)), mode="constant")
        sal = self.sess.run(None, {"mel": mel[None, :, :]})[0][0, :n_frames]  # (t, 360)
        return self._decode(sal, thred)

    def _decode(self, sal: np.ndarray, thred: float) -> np.ndarray:
        center = np.argmax(sal, axis=1).astype(np.int64)
        sal_pad = np.pad(sal, ((0, 0), (4, 4)))
        center += 4
        idx = center[:, None] + np.arange(-4, 5)[None, :]
        todo_sal = np.take_along_axis(sal_pad, idx, axis=1)
        todo_cents = self.cents[idx]
        prod = (todo_sal * todo_cents).sum(axis=1)
        wsum = todo_sal.sum(axis=1)
        dev = prod / np.maximum(wsum, 1e-12)
        maxx = sal.max(axis=1)
        dev[maxx <= thred] = 0.0
        f0 = 10.0 * (2.0 ** (dev / 1200.0))
        f0[f0 == 10.0] = 0.0
        return f0.astype(np.float32)


# --------------------------------------------------------------------------- #
# ContentVec (ONNX) feature extractor
# --------------------------------------------------------------------------- #
class ContentVecOnnx:
    def __init__(self, model_path: str, providers=None, threads: int = 0):
        prov = providers or ["CPUExecutionProvider"]
        key = ("contentvec", _file_sig(model_path),
               tuple(_provider_token(p) for p in prov), _resolve_threads(threads))
        cached = _base_cache_get(key)
        if cached is not None:
            self.__dict__.update(cached.__dict__)
            return
        self.sess = _create_session(model_path, prov, threads)
        self.providers = self.sess.get_providers()
        _base_cache_put(key, self)

    def features(self, x16: np.ndarray) -> np.ndarray:
        """ContentVec features, float32 (Tcv, 768) at 50 fps."""
        x16 = np.ascontiguousarray(x16, dtype=np.float32).reshape(1, -1)
        out = self.sess.run(None, {"audio": x16})[0]
        return np.asarray(out, dtype=np.float32)[0]


# --------------------------------------------------------------------------- #
# RVC feature index (faiss IndexFlatL2 equivalent, numpy or torch CUDA)
# --------------------------------------------------------------------------- #
class IndexSearcher:
    """Brute-force L2 top-k retrieval over index.npy (N, 768) fp16 rows.

    RVC's faiss pipeline: score, ix = index.search(npy, k); weight = (1/score)^2;
    weight /= sum(weight); npy = sum(big_npy[ix] * weight).  faiss returns
    *squared* L2 distances.  Rows are raw (unnormalised) ContentVec features.
    """

    def __init__(self, index_path: str, device: str = "auto", max_rows: int | None = None,
                 k: int = 8, use_torch: bool = True, verbose: bool = True):
        self.k = int(k)
        self.index_path = index_path
        raw = np.load(index_path, mmap_mode="r")
        if raw.ndim != 2:
            raise ValueError("index.npy must be 2-D, got %r" % (raw.shape,))
        n_total = raw.shape[0]
        if max_rows and max_rows < n_total:
            step = int(np.ceil(n_total / max_rows))
            raw = raw[::step][:max_rows]
        # index.npy is already fp16 (RVC faiss export): keep the memmap-backed
        # fp16 view instead of copying 91 MB for no reason.  The fp32 matrix
        # used by the CPU search is built lazily once (see _cpu_cache()).
        if raw.dtype != np.float16:
            self.rows_f16 = np.ascontiguousarray(raw).astype(np.float16)
        else:
            self.rows_f16 = np.ascontiguousarray(raw)
        self.n_rows = self.rows_f16.shape[0]
        self.device = "cpu"
        self._torch = None
        self._lock = threading.Lock()
        self._R = None       # cached float32 rows for the CPU search
        self._r2 = None      # cached squared row norms

        if use_torch:
            try:
                import torch

                want_cuda = device in ("auto", "cuda") and torch.cuda.is_available()
                if want_cuda and device != "cpu":
                    t = torch.from_numpy(self.rows_f16.astype(np.float32)).to("cuda")
                    self._torch = (torch, t, (t * t).sum(dim=1))
                    self.device = "cuda"
            except Exception as exc:  # pragma: no cover - fallback path
                if verbose:
                    print("[index] torch CUDA unavailable (%r); using numpy CPU" % (exc,), flush=True)
        if verbose:
            print("[index] %d rows x %d (k=%d) search backend=%s" %
                  (self.n_rows, self.rows_f16.shape[1], self.k, self.device), flush=True)

    def _cpu_cache(self):
        """Build (rows_f32, row_norm_sq) once.

        Rebuilding ``rows_f16.astype(float32)`` + row norms on every chunk cost
        ~350-540 ms per 0.5 s chunk on this PC (measured, girl_1 59k rows); the
        cached matrix brings the search to ~75-80 ms.  Memory: N*768*4 bytes
        (~180 MB for 59k rows) — acceptable on a 4 GB+ PC and on Colab.
        """
        R, r2 = self._R, self._r2
        if R is not None and r2 is not None:
            return R, r2
        with self._lock:
            if self._R is None or self._r2 is None:
                n = self.rows_f16.shape[0]
                R = np.empty((n, self.rows_f16.shape[1]), dtype=np.float32)
                chunk = 16384
                for s in range(0, n, chunk):
                    R[s:s + chunk] = self.rows_f16[s:s + chunk]
                self._R = R
                self._r2 = (R * R).sum(axis=1)
            return self._R, self._r2

    def search(self, q: np.ndarray) -> np.ndarray:
        """q: (T, 768) float32 -> (T, 768) float32 weighted top-k average."""
        q = np.ascontiguousarray(q, dtype=np.float32)
        k = min(self.k, self.n_rows)
        if self._torch is not None:
            torch, rows_t, rows_t2 = self._torch
            qt = torch.from_numpy(q).to("cuda")
            d = (qt * qt).sum(dim=1)[:, None] + rows_t2[None, :] - 2.0 * (qt @ rows_t.T)
            d = d.clamp_min_(0.0)
            score, ix = torch.topk(d, k, dim=1, largest=False)
            w = (1.0 / score.clamp_min(1e-9)) ** 2
            w = w / w.sum(dim=1, keepdim=True)
            idx = ix.long()
            # weighted average of rows without materialising (T, k, 768)
            out = torch.zeros((q.shape[0], rows_t.shape[1]), dtype=torch.float32, device="cuda")
            for j in range(k):
                out += rows_t[idx[:, j]] * w[:, j:j + 1]
            return out.cpu().numpy()

        # numpy CPU: cached fp32 rows, processed in row chunks to bound peak RAM.
        R, r2 = self._cpu_cache()
        q2 = (q * q).sum(axis=1)
        best_d = np.full((q.shape[0], k), np.inf, dtype=np.float32)
        best_i = np.zeros((q.shape[0], k), dtype=np.int64)
        chunk = 16384
        for s in range(0, R.shape[0], chunk):
            Rs = R[s:s + chunk]
            d = q2[:, None] + r2[None, s:s + chunk] - 2.0 * (q @ Rs.T)
            np.maximum(d, 0.0, out=d)
            kk = min(k, d.shape[1])
            part = np.argpartition(d, kk - 1, axis=1)[:, :kk]
            part_d = np.take_along_axis(d, part, axis=1)
            cand_d = np.concatenate([best_d, part_d], axis=1)
            cand_i = np.concatenate([best_i, part + s], axis=1)
            order = np.argsort(cand_d, axis=1)[:, :k]
            best_d = np.take_along_axis(cand_d, order, axis=1)
            best_i = np.take_along_axis(cand_i, order, axis=1)
        w = (1.0 / np.maximum(best_d, 1e-9)) ** 2
        w = w / w.sum(axis=1, keepdims=True)
        out = np.zeros((q.shape[0], R.shape[1]), dtype=np.float32)
        for j in range(k):
            out += R[best_i[:, j]] * w[:, j:j + 1]
        return out


# --------------------------------------------------------------------------- #
# Main RVC pipeline
# --------------------------------------------------------------------------- #
@dataclass
class RVCConfig:
    voice_dir: str = DEFAULT_VOICE_DIR
    models_dir: str = DEFAULT_MODELS_DIR
    pitch: float = 0.0            # semitones (0 = keep source pitch, correct for this voice)
    index_rate: float = 0.5       # 0..1 blend of retrieved features
    protect: float = 0.33         # <0.5: keep raw features on unvoiced frames
    index_k: int = 8
    index_rows: int | None = None # cap rows (None = all 51418)
    index_device: str = "auto"    # auto | cuda | cpu
    use_torch_index: bool = True
    providers: list | None = None # e.g. ["CUDAExecutionProvider", "CPUExecutionProvider"]
    threads: int = 0
    verbose: bool = True
    lead: int = STREAM_LEAD_16K   # measured output lead (16k samples), used by streaming


class RVCPipeline:
    def __init__(self, cfg: RVCConfig | None = None):
        self.cfg = cfg or RVCConfig()
        c = self.cfg
        vdir, mdir = c.voice_dir, c.models_dir

        def _find(name: str, *dirs: str) -> str:
            for d in dirs:
                if d and os.path.isfile(os.path.join(d, name)):
                    return os.path.join(d, name)
            # last resort: <voice_dir>/../models
            alt = os.path.join(os.path.dirname(os.path.abspath(vdir)), "models", name)
            if os.path.isfile(alt):
                return alt
            return os.path.join(dirs[0] or vdir, name)

        voice_files = ("voice.onnx", "index.npy", "rvc.json")
        model_files = ("contentvec.onnx", "rmvpe.onnx", "mel_basis.npy")
        self.voice_path = _find("voice.onnx", vdir, mdir)
        self.index_path = _find("index.npy", vdir, mdir)
        self.rvc_json_path = _find("rvc.json", vdir, mdir)
        self.contentvec_path = _find("contentvec.onnx", mdir, vdir)
        self.rmvpe_path = _find("rmvpe.onnx", mdir, vdir)
        self.mel_basis_path = _find("mel_basis.npy", mdir, vdir)
        self.voice_dir = os.path.dirname(self.voice_path)
        self.models_dir = os.path.dirname(self.contentvec_path)
        for p in (self.voice_path, self.contentvec_path, self.rmvpe_path, self.mel_basis_path):
            if not os.path.isfile(p):
                raise FileNotFoundError("missing model file: %s" % p)

        self.meta = {}
        if os.path.isfile(self.rvc_json_path):
            with open(self.rvc_json_path, "r", encoding="utf-8") as f:
                self.meta = json.load(f)

        providers = _resolve_providers(c.providers)
        self.providers = providers

        t0 = time.perf_counter()
        self.rmvpe = RMVPEOnnx(self.rmvpe_path, self.mel_basis_path, providers, c.threads)
        self.contentvec = ContentVecOnnx(self.contentvec_path, providers, c.threads)
        self.voice = _create_session(self.voice_path, providers, c.threads)
        self.voice_inputs = [i.name for i in self.voice.get_inputs()]
        self.voice_providers = self.voice.get_providers()
        self.load_sec = time.perf_counter() - t0

        self.index = None
        self.index_load_sec = 0.0
        if c.index_rate > 0 and os.path.isfile(self.index_path):
            t_idx = time.perf_counter()
            self.index = IndexSearcher(
                self.index_path, device=c.index_device, max_rows=c.index_rows,
                k=c.index_k, use_torch=c.use_torch_index, verbose=c.verbose,
            )
            self.index_load_sec = time.perf_counter() - t_idx
        if c.verbose:
            print("[rvc] models loaded in %.2fs (index %.2fs) | providers=%s | voice providers=%s | rvc.json=%s" %
                  (self.load_sec, self.index_load_sec, [_provider_token(p) for p in providers],
                   self.voice_providers, {k: self.meta.get(k) for k in
                   ("sr", "version", "base", "epochs", "f0_median", "has_index")}), flush=True)

    def release(self) -> None:
        """Drop the per-voice ONNX session and index cache (base models stay cached)."""
        try:
            self.voice = None
        except Exception:  # noqa: BLE001
            pass
        self.index = None

    # ------------------------------------------------------------------ #
    @property
    def sr(self) -> int:
        return SR48

    def _voice_infer(self, feats: np.ndarray, pitch: np.ndarray, pitchf: np.ndarray,
                     head: int = 0, sid: int = 0) -> np.ndarray:
        """feats: (T, 768) -> audio float32 1-D @48k, length (T-head)*480."""
        feats = np.ascontiguousarray(feats, dtype=np.float32)
        T = int(feats.shape[0])
        p_len = np.array([T], dtype=np.int64)
        pitch = np.ascontiguousarray(pitch[:T], dtype=np.int64).reshape(1, T)
        pitchf = np.ascontiguousarray(pitchf[:T], dtype=np.float32).reshape(1, T)
        feed = {
            "feats": feats.reshape(1, T, -1),
            "p_len": p_len,
            "pitch": pitch,
            "pitchf": pitchf,
            "sid": np.array([sid], dtype=np.int64),
        }
        if "head" in self.voice_inputs:
            feed["head"] = np.array(head, dtype=np.int64)
        out = self.voice.run(["audio"], feed)[0]
        return np.asarray(out, dtype=np.float32).reshape(-1)

    def convert_16k(self, x16: np.ndarray, pitch_shift: float | None = None,
                    index_rate: float | None = None, protect: float | None = None,
                    head: int = 0, return_debug: bool = False):
        """Convert 16 kHz mono float32 audio -> 48 kHz mono float32.

        Returns audio (float32 @48k) or (audio, debug) when return_debug=True.
        """
        c = self.cfg
        x16 = np.ascontiguousarray(x16, dtype=np.float32).reshape(-1)
        pitch_shift = c.pitch if pitch_shift is None else float(pitch_shift)
        index_rate = c.index_rate if index_rate is None else float(index_rate)
        protect = c.protect if protect is None else float(protect)
        timings = {}

        t0 = time.perf_counter()
        f0 = self.rmvpe.f0(x16)
        if pitch_shift != 0.0:
            f0 = f0 * (2.0 ** (pitch_shift / 12.0))
        timings["rmvpe"] = time.perf_counter() - t0

        t0 = time.perf_counter()
        feats50 = self.contentvec.features(x16)          # (Tcv, 768) @50 fps
        timings["contentvec"] = time.perf_counter() - t0

        t0 = time.perf_counter()
        raw50 = feats50
        if self.index is not None and index_rate > 0.0:
            idx50 = self.index.search(feats50)
            blend50 = idx50 * index_rate + raw50 * (1.0 - index_rate)
        else:
            blend50 = raw50
        # 50 fps -> 100 fps (nearest duplicate), matching RVC
        feats100 = np.repeat(blend50, CV_UPSAMPLE, axis=0)
        raw100 = np.repeat(raw50, CV_UPSAMPLE, axis=0)
        T = feats100.shape[0]
        timings["index"] = time.perf_counter() - t0

        # pitch is already at 100 fps; align to the first T frames of the chunk
        if f0.shape[0] < T:
            f0 = np.pad(f0, (0, T - f0.shape[0]))
        f0 = f0[:T]
        pitchf = f0.astype(np.float32)
        pitch = f0_to_coarse_pitch(f0)

        # protect: on unvoiced frames blend back toward raw (un-indexed) features
        if self.index is not None and index_rate > 0.0 and protect < 0.5:
            pitchff = np.where(pitchf > 0, 1.0, protect).astype(np.float32)[:, None]
            feats100 = (feats100 * pitchff + raw100 * (1.0 - pitchff)).astype(np.float32)

        t0 = time.perf_counter()
        audio = self._voice_infer(feats100, pitch, pitchf, head=head)
        timings["voice"] = time.perf_counter() - t0

        if return_debug:
            dbg = {
                "f0": f0, "feats50": raw50, "feats100": feats100,
                "pitch": pitch, "pitchf": pitchf, "timings": timings,
                "out_samples": int(audio.size), "T": T,
            }
            return audio, dbg
        return audio

    def convert(self, audio: np.ndarray, sr: int, pitch_shift: float | None = None,
                index_rate: float | None = None, protect: float | None = None,
                return_debug: bool = False):
        """Convert arbitrary-rate mono audio -> 48 kHz mono float32 (RVC output)."""
        a = np.asarray(audio, dtype=np.float32)
        if a.ndim > 1:
            a = a.mean(axis=1)
        x16 = resample_audio(a, sr, SR16)
        return self.convert_16k(x16, pitch_shift, index_rate, protect, return_debug=return_debug)

    def warmup(self, seconds: float = 0.8) -> float:
        """Run one dummy chunk (zeros) so ONNX kernels / CUDA graphs are hot."""
        n = int(round(seconds * SR16))
        t0 = time.perf_counter()
        self.convert_16k(np.zeros(n, dtype=np.float32))
        return time.perf_counter() - t0

    # ------------------------------------------------------------------ #
    # Streaming helper: stateless overlap channel
    # ------------------------------------------------------------------ #
    def stream_chunk(self, ctx16: np.ndarray, block16: np.ndarray,
                     crossfade16: int = 480, **kw) -> np.ndarray:
        """Convert (context + block) and return (B + X) samples of audio @48k.

        Input layout: ctx16 ends exactly at the block start; block16 is the new
        block of B samples.  The returned array covers input times
        [block_start - X, block_start + B) in 48k samples, i.e. `3*X` samples
        of overlap (the previous block's tail) followed by `3*B` new samples.

        The client crossfades the first `3*X` samples with its saved previous
        tail (which covered the same input interval, so both sides are
        time-aligned), then appends the remaining `3*B` samples.

        `ctx16` must have at least `X + 400` samples; for a stable output grid
        use context/block lengths that are multiples of 320 samples @16k.
        """
        ctx16 = np.ascontiguousarray(ctx16, dtype=np.float32).reshape(-1)
        block16 = np.ascontiguousarray(block16, dtype=np.float32).reshape(-1)
        B = block16.size
        C = ctx16.size
        X = int(crossfade16)
        if C < X + 400:
            raise ValueError("context too short: need >= %d samples, got %d" % (X + 400, C))
        x = np.concatenate([ctx16, block16])
        # Voice output @16k is 320 samples shorter than the input (for a
        # 320-multiple input) and leads the input by a small amount.  Padding
        # 320 zeros at the end restores exact length; the raw output is then
        # sliced starting at a fixed offset.  The streaming lead is calibrated
        # so the block starts exactly at the start of the returned segment
        # (measured against full-file conversion: ~1 frame, i.e. 320 samples).
        out48 = self.convert_16k(np.concatenate([x, np.zeros(CV_HOP, dtype=np.float32)]), **kw)
        out16_len = out48.size // 3
        s = max(0, C - X - int(self.cfg.lead))
        # Return output covering input [C - X, C + B): first X*3 samples are the
        # overlap region (previous block tail), then B*3 new block samples.
        need = B + X
        e = s + need
        if out16_len < e:
            out48 = np.pad(out48, (0, (e - out16_len) * 3))
        seg = out48[s * 3:(s + need) * 3]
        return seg.astype(np.float32)

    @staticmethod
    def crossfade_tail(prev_tail: np.ndarray | None, chunk48: np.ndarray, x48: int) -> np.ndarray:
        """Crossfade the first x48 samples of chunk48 with prev_tail.

        prev_tail: last x48 samples of the *unfaded* previous chunk (or None).
        Returns a copy of chunk48 with its first x48 samples crossfaded.
        """
        out = np.array(chunk48, dtype=np.float32, copy=True)
        if prev_tail is not None and x48 > 0:
            n = min(x48, out.size, prev_tail.size)
            t = np.linspace(0.0, 1.0, n, endpoint=False, dtype=np.float32)
            out[:n] = prev_tail[-n:] * (1.0 - t) + out[:n] * t
        return out


# --------------------------------------------------------------------------- #
# Metrics + CLI
# --------------------------------------------------------------------------- #
def _voice_f0_median(x: np.ndarray, sr: int, rmvpe: RMVPEOnnx | None = None) -> float:
    """Median voiced f0 (Hz) using the RMVPE model if provided, else pyin."""
    if rmvpe is not None:
        x16 = resample_audio(x, sr, SR16) if sr != SR16 else x
        f0 = rmvpe.f0(x16)
        v = f0[f0 > 0]
        return float(np.median(v)) if v.size else 0.0
    try:
        import librosa
        x16 = resample_audio(x, sr, SR16) if sr != SR16 else x
        f0, _, _ = librosa.pyin(x16.astype(np.float32), fmin=65, fmax=1000, sr=SR16,
                                frame_length=1024, hop_length=160)
        v = f0[~np.isnan(f0)]
        return float(np.median(v)) if v.size else 0.0
    except Exception:
        return 0.0


def _write_wav(path: str, audio: np.ndarray, sr: int = SR48) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    y = np.clip(np.asarray(audio, dtype=np.float32).reshape(-1), -1.0, 1.0)
    sf.write(path, y, sr, subtype="PCM_16")


def _cmd_convert(args) -> int:
    cfg = RVCConfig(voice_dir=args.voice_dir, models_dir=args.models_dir,
                    pitch=args.pitch, index_rate=args.index_rate, protect=args.protect,
                    index_rows=args.index_rows, index_device=args.index_device,
                    verbose=True)
    pipe = RVCPipeline(cfg)
    audio, sr = sf.read(args.input, dtype="float32")
    if audio.ndim > 1:
        audio = audio.mean(axis=1)
    print("[in]  %s | %d Hz | %.2f s | rms=%.4f centroid=%.0f Hz" %
          (args.input, sr, audio.size / sr, rms(audio), spectral_centroid(audio, sr)), flush=True)
    if args.max_seconds:
        audio = audio[: int(sr * args.max_seconds)]
    t0 = time.perf_counter()
    out48, dbg = pipe.convert(audio, sr, return_debug=True)
    total = time.perf_counter() - t0
    dur_in = audio.size / sr
    dur_out = out48.size / SR48
    t = dbg["timings"]
    _write_wav(args.output, out48)
    out_cent = spectral_centroid(out48, SR48)
    in_cent48 = spectral_centroid(resample_audio(audio, sr, SR48), SR48)
    f0_in = _voice_f0_median(audio, sr, pipe.rmvpe)
    f0_out = _voice_f0_median(out48, SR48, pipe.rmvpe)
    idx_pct = 100.0 * t["index"] / total
    print("[out] %s | %d Hz | %.3f s | rms=%.4f centroid=%.0f Hz (in48 %.0f) | f0 median %.1f -> %.1f Hz" %
          (args.output, SR48, dur_out, rms(out48), out_cent, in_cent48, f0_in, f0_out), flush=True)
    print("[time] total %.2fs for %.2fs input = %.2fs per 1s audio | rmvpe %.2fs (%.0f%%) contentvec %.2fs (%.0f%%) index %.2fs (%.0f%%) voice %.2fs (%.0f%%)" %
          (total, dur_in, total / max(dur_in, 1e-9), t["rmvpe"], 100 * t["rmvpe"] / total,
           t["contentvec"], 100 * t["contentvec"] / total, t["index"], idx_pct, t["voice"], 100 * t["voice"] / total), flush=True)
    # per-stage realtime factor
    print("[rtf] rmvpe %.2fx contentvec %.2fx index %.2fx voice %.2fx (elapsed/audio-duration)" %
          (t["rmvpe"] / dur_in, t["contentvec"] / dur_in, t["index"] / dur_in, t["voice"] / dur_in), flush=True)
    print("[len] T=%d frames, out=%d samples @48k (input @16k would be %d samples, out@16k=%.0f)" %
          (dbg["T"], out48.size, int(round(dur_in * SR16)), out48.size / 3), flush=True)
    return 0


def _cmd_bench(args) -> int:
    cfg = RVCConfig(voice_dir=args.voice_dir, models_dir=args.models_dir,
                    pitch=args.pitch, index_rate=args.index_rate, protect=args.protect,
                    index_rows=args.index_rows, index_device=args.index_device, verbose=True)
    pipe = RVCPipeline(cfg)
    w = pipe.warmup(0.8)
    print("[warmup] %.2fs" % w, flush=True)
    for dur in [0.5, 0.8, 1.0, 2.0]:
        n = int(round(dur * SR16))
        x = (np.random.default_rng(1).standard_normal(n) * 0.05).astype(np.float32)
        # repeat to reduce variance and report per-second
        reps = 2 if dur <= 1.0 else 1
        t0 = time.perf_counter()
        for _ in range(reps):
            y = pipe.convert_16k(x)
        dt = (time.perf_counter() - t0) / reps
        print("[bench] chunk %.1fs (T=%d frames) -> %.2fs  (%.2fs per 1s audio, RTF %.2fx)" %
              (dur, int(round((n - 80) / 320)) * 2, dt, dt / dur, dt / dur), flush=True)
    return 0


def _cmd_simulate(args) -> int:
    """Simulate streaming: context + block, overlap crossfade, compare with full conversion."""
    cfg = RVCConfig(voice_dir=args.voice_dir, models_dir=args.models_dir,
                    pitch=args.pitch, index_rate=args.index_rate, protect=args.protect,
                    index_rows=args.index_rows, index_device=args.index_device, verbose=True)
    pipe = RVCPipeline(cfg)
    audio, sr = sf.read(args.input, dtype="float32")
    if audio.ndim > 1:
        audio = audio.mean(axis=1)
    if args.max_seconds:
        audio = audio[: int(sr * args.max_seconds)]
    x16 = resample_audio(audio, sr, SR16)

    C = int(round(args.context * SR16)) // 320 * 320
    B = int(round(args.block * SR16)) // 320 * 320
    X = int(round(args.crossfade * SR16)) // 160 * 160
    X = max(X, 320)
    print("[sim] context=%.2fs (%d) block=%.2fs (%d) crossfade=%.2fs (%d) | input %.2fs" %
          (C / SR16, C, B / SR16, B, X / SR16, X, x16.size / SR16), flush=True)
    # zero-pad input at the start so the first block has full context
    x = np.concatenate([np.zeros(C, dtype=np.float32), x16])
    n_blocks = int(np.ceil(x16.size / B))
    # x is padded with C zeros at the start; block i starts at padded index C + i*B
    stitched = np.zeros(n_blocks * B * 3, dtype=np.float32)
    prev_tail = None
    lat = []
    for i in range(n_blocks):
        start = C + i * B                      # input index (padded coords) of block start
        block = x[start:start + B]
        if block.size < B:
            block = np.pad(block, (0, B - block.size))
        ctx = x[start - C:start]
        t0 = time.perf_counter()
        seg = pipe.stream_chunk(ctx, block, crossfade16=X)   # (B + X) * 3 samples
        lat.append(time.perf_counter() - t0)
        if i == 0:
            out_block = seg[3 * X:3 * X + B * 3]
        else:
            out_block = seg[:B * 3].copy()
            n = 3 * X
            t = np.linspace(0.0, 1.0, n, endpoint=False, dtype=np.float32)
            out_block[:n] = prev_tail * (1.0 - t) + seg[:n] * t
        stitched[i * B * 3:(i + 1) * B * 3] = out_block
        prev_tail = seg[3 * B:3 * B + 3 * X].copy()
    out = np.concatenate([np.zeros(C * 3, dtype=np.float32), stitched])  # align to input timeline
    out = out[: x16.size * 3]
    t_full0 = time.perf_counter()
    ref = pipe.convert_16k(x16)
    t_full = time.perf_counter() - t_full0
    _write_wav(args.output, out)
    _write_wav(args.output.replace(".wav", "_full.wav"), ref)

    # NOTE: voice.onnx samples latent noise (torch.randn_like in the flow), so
    # chunked and full conversions are NOT sample-identical.  Compare the
    # perceptual / temporal invariants instead: level, timbre, f0, envelope
    # alignment, and click energy at block joins.
    def env(x, hop=480):
        n = x.size // hop
        return np.sqrt((x[: n * hop].reshape(n, hop) ** 2).mean(axis=1))
    es, ef = env(out), env(ref)
    m = min(es.size, ef.size)
    lag_best = 0
    best_c = -1.0
    for lag in range(-20, 21):
        if lag >= 0:
            a, b = es[: m - lag], ef[lag:m]
        else:
            a, b = es[-lag:m], ef[: m + lag]
        k = min(a.size, b.size)
        if k < 10:
            continue
        c = float(np.corrcoef(a[:k], b[:k])[0, 1])
        if c > best_c:
            best_c, lag_best = c, lag
    # click metric: biggest sample-to-sample jump within +/-2 ms of a block join
    # vs the p99.9 jump in the body of the signal
    d = np.abs(np.diff(out))
    body_p999 = float(np.percentile(d, 99.9)) if d.size else 0.0
    join_max = 0.0
    for i in range(1, n_blocks):
        j = i * B * 3
        s = max(0, j - 96)
        e = min(d.size, j + 96)
        join_max = max(join_max, float(d[s:e].max()) if e > s else 0.0)
    f0_sim = _voice_f0_median(out, SR48, pipe.rmvpe)
    f0_full = _voice_f0_median(ref, SR48, pipe.rmvpe)
    print("[sim] %d blocks | per-block latency: median %.0f ms, p95 %.0f ms, max %.0f ms | audio per block %.0f ms" %
          (n_blocks, 1000 * np.median(lat), 1000 * np.percentile(lat, 95), 1000 * max(lat), 1000 * B / SR16), flush=True)
    print("[sim] full-convert %.2fs (%.2fs/s audio); chunk latency / audio = %.2fx" %
          (t_full, t_full / (x16.size / SR16), float(np.median(lat)) / (B / SR16)), flush=True)
    print("[sim] sim: rms=%.4f centroid=%.0fHz f0=%.1fHz | full: rms=%.4f centroid=%.0fHz f0=%.1fHz" %
          (rms(out), spectral_centroid(out, SR48), f0_sim, rms(ref), spectral_centroid(ref, SR48), f0_full), flush=True)
    print("[sim] envelope corr (10ms) = %.3f at lag %d frames | boundary jump max=%.4f vs body p99.9=%.4f" %
          (best_c, lag_best, join_max, body_p999), flush=True)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="RVC v2 48k ONNX offline/streaming inference")
    ap.add_argument("--voice-dir", default=DEFAULT_VOICE_DIR, help="dir with voice.onnx/index.npy/rvc.json")
    ap.add_argument("--models-dir", default=DEFAULT_MODELS_DIR, help="dir with contentvec.onnx/rmvpe.onnx/mel_basis.npy")
    ap.add_argument("--input", help="input wav/mp3 (use with --output)")
    ap.add_argument("--output", default=os.path.join(_PKG_DIR, "out.wav"))
    ap.add_argument("--pitch", type=float, default=0.0, help="semitones; 0 = keep source pitch")
    ap.add_argument("--index-rate", type=float, default=0.5)
    ap.add_argument("--protect", type=float, default=0.33)
    ap.add_argument("--index-rows", type=int, default=None, help="cap index rows (default all)")
    ap.add_argument("--index-device", default="auto", choices=["auto", "cuda", "cpu"])
    ap.add_argument("--max-seconds", type=float, default=0.0)
    ap.add_argument("--bench", action="store_true")
    ap.add_argument("--simulate-stream", action="store_true")
    ap.add_argument("--context", type=float, default=0.32, help="streaming context seconds")
    ap.add_argument("--block", type=float, default=0.5, help="streaming block seconds")
    ap.add_argument("--crossfade", type=float, default=0.03, help="streaming crossfade seconds")
    args = ap.parse_args(argv)
    if args.bench:
        return _cmd_bench(args)
    if args.simulate_stream:
        if not args.input:
            ap.error("--simulate-stream requires --input")
        return _cmd_simulate(args)
    if not args.input:
        ap.error("--input is required (or use --bench / --simulate-stream)")
    return _cmd_convert(args)


if __name__ == "__main__":
    sys.exit(main())
