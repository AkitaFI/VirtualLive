# -*- coding: utf-8 -*-
"""Local streaming client (Windows/macOS/Linux): microphone -> RVC server -> virtual cable.

The heavy RVC v2 model runs on the server (`server_streaming.py`); this process
only captures the mic at 48 kHz, batches it into blocks, sends
(context + block) @16 kHz over HTTP, and plays the returned 48 kHz audio into
the platform virtual cable: `CABLE Input (VB-Audio Virtual Cable)` on Windows,
`BlackHole 2ch` on macOS, `VirtualLive_Cable` on Linux (or --monitor speakers).

Streaming protocol (must match server_streaming.py):
  GET  /health  -> layout: ctx_samples, block_samples, fade_samples, sr_in, sr_out
  POST /convert?ctx=&block=&fade=
       body : float32[ctx + block] @16 kHz
       reply: float32[block + fade] @48 kHz  (fade = overlap with previous tail)

Each request is handled in order (one in-flight, keep-alive session).  The
server is stateless: context is the last `ctx` input samples before the block,
sent again with every request, so a reconnect only needs fresh context.

Typical usage:
  python client_rvc.py --list-devices
  python client_rvc.py --url http://127.0.0.1:8788
  python client_rvc.py --url http://127.0.0.1:8788 --monitor
  python client_rvc.py --url ... --in-dev "USB PnP Audio Device" \
      --out-dev "CABLE Input (VB-Audio Virtual Cable)@MME" --target-buffer 0.8

Device specs: on Windows `<name>@<API>` (e.g. `@MME`, `@WASAPI`) selects a host
API; on macOS/Linux a plain device name (or index) is used.  The launcher passes
the names explicitly through RVC_IN_DEV / RVC_OUT_DEV.

Env fallbacks: RVC_URL, RVC_IN_DEV, RVC_OUT_DEV.
"""
from __future__ import annotations

import argparse
import collections
import os
import sys
import threading
import time

import numpy as np
import sounddevice as sd
from scipy.signal import resample_poly

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

try:
    import device_util
except Exception:  # noqa: BLE001
    device_util = None  # type: ignore[assignment]

# The launcher reads our stdout as UTF-8; make sure Cyrillic device names survive
# even when stdout is a pipe (Windows would otherwise use cp1251).
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

SR_IN = 48000          # mic / cable rate
SR_NET = 16000         # model input rate
MAX_BLOCK = 2.0
IS_WIN = os.name == "nt"


def _default_out_dev() -> str:
    """Default output device: the platform virtual cable (or RVC_OUT_DEV)."""
    env = os.environ.get("RVC_OUT_DEV", "").strip()
    if env:
        return env
    if device_util is not None:
        try:
            return device_util.default_out_spec()
        except Exception:  # noqa: BLE001
            pass
    return "CABLE Input (VB-Audio Virtual Cable)" if IS_WIN else (
        "BlackHole 2ch" if sys.platform == "darwin" else "VirtualLive_Cable")


def _default_in_dev() -> str:
    """Default input device: RVC_IN_DEV, else the OS default input (or a Windows MME hint)."""
    env = os.environ.get("RVC_IN_DEV", "").strip()
    if env:
        return env
    if device_util is not None:
        try:
            spec = device_util.default_mic_spec()
            if spec:
                return spec
        except Exception:  # noqa: BLE001
            pass
    return "Микрофон (3- USB PnP Audio Device)@MME" if IS_WIN else ""


# --------------------------------------------------------------------------- #
# device helpers
# --------------------------------------------------------------------------- #
def list_devices() -> None:
    apis = sd.query_hostapis()
    devs = sd.query_devices()
    print("%-4s %-7s %-9s %-9s %s" % ("idx", "hostapi", "in", "out", "name"))
    for i, d in enumerate(devs):
        if d["max_input_channels"] <= 0 and d["max_output_channels"] <= 0:
            continue
        print("%-4d %-7d %-9d %-9d %s" % (
            i, d["hostapi"], d["max_input_channels"], d["max_output_channels"], d["name"]))
    print("\nHost APIs:")
    for i, a in enumerate(apis):
        print("  %d: %s (%d devices, default in=%s out=%s)" % (
            i, a["name"], a["device_count"], a.get("default_input_device"),
            a.get("default_output_device")))


def resolve_device(dev, kind: str | None = None):
    """Name substring / index / None -> (PortAudio index, display name).

    Windows: a `name@API` suffix selects a specific audio API, e.g.
    "Микрофон (3- USB PnP Audio Device)@MME". On some USB audio drivers only
    the MME path returns real capture data (WASAPI shared capture can be silent);
    WASAPI is preferred on ties when no API is given.
    macOS/Linux: the spec is a plain device name (or index); matching is by
    exact name, then substring, with the OS default / virtual cable preferred.
    """
    if device_util is not None:
        try:
            return device_util.resolve(dev, kind or "input")
        except Exception:  # noqa: BLE001
            pass
    if dev is None:
        return None, "(default)"
    if isinstance(dev, int):
        return dev, sd.query_devices(dev)["name"]
    s = str(dev).strip()
    if not s:
        return None, "(default)"
    if s.isdigit():
        i = int(s)
        return i, sd.query_devices(i)["name"]
    api_want = None
    if "@" in s:
        s, api_want = s.rsplit("@", 1)
        s, api_want = s.strip(), api_want.strip().upper()
    apis = sd.query_hostapis()
    hits = []
    for i, d in enumerate(sd.query_devices()):
        nm = d["name"]
        # MME truncates device names to 31 chars, so match on either side's prefix too.
        match = (nm == s or (s.lower() in nm.lower())
                 or (len(nm) >= 16 and s[:len(nm)].lower() == nm.lower()))
        if match:
            api = apis[d["hostapi"]]["name"]
            if api_want and api_want not in api.upper():
                continue
            hits.append((i, api, d))
    if not hits:
        raise RuntimeError("device not found: %r  (use --list-devices)" % (dev,))
    wasapi = [h for h in hits if "WASAPI" in h[1]]
    pick = (wasapi or hits)[0]
    return pick[0], "%s (%s)" % (pick[2]["name"], pick[1])


# --------------------------------------------------------------------------- #
# audio conversion
# --------------------------------------------------------------------------- #
def resample_48k_to_16k(x48: np.ndarray) -> np.ndarray:
    """Exact 1/3 decimation (48000 -> 16000), polyphase anti-alias."""
    x48 = np.asarray(x48, dtype=np.float32).reshape(-1)
    if x48.size == 0:
        return np.zeros(0, dtype=np.float32)
    return resample_poly(x48, 1, 3).astype(np.float32)


class NetClient:
    """Keep-alive HTTP client with reconnect and layout negotiation."""

    def __init__(self, url: str, timeout: float = 30.0):
        import requests

        self.url = url.rstrip("/")
        self.timeout = float(timeout)
        self.session = requests.Session()
        self.layout = None

    def health(self) -> dict:
        r = self.session.get(self.url + "/health", timeout=10)
        r.raise_for_status()
        return r.json()

    def wait_ready(self, retries: int = 240) -> dict:
        last = None
        for i in range(retries):
            try:
                info = self.health()
                if info.get("ready"):
                    return info
                last = "not ready"
            except Exception as exc:  # noqa: BLE001
                last = repr(exc)
            if i % 5 == 0:
                print("[client] waiting for server (%d): %s" % (i, last), flush=True)
            time.sleep(2.0)
        raise RuntimeError("server not ready after %d attempts: %s" % (retries, last))

    def reconnect(self, tries: int = 20) -> dict:
        self.session.close()
        import requests

        self.session = requests.Session()
        for i in range(tries):
            try:
                info = self.wait_ready(retries=3)
                return info
            except Exception as exc:  # noqa: BLE001
                print("[client] reconnect %d failed: %r" % (i, exc), flush=True)
                time.sleep(2.0)
        raise RuntimeError("could not reconnect")

    def convert(self, payload: np.ndarray, ctx: int, block: int, fade: int) -> np.ndarray:
        params = {"ctx": int(ctx), "block": int(block), "fade": int(fade)}
        data = np.ascontiguousarray(payload, dtype="<f4").tobytes()
        r = self.session.post(
            self.url + "/convert", params=params, data=data,
            headers={"Content-Type": "application/octet-stream"},
            timeout=self.timeout,
        )
        r.raise_for_status()
        out = np.frombuffer(r.content, dtype="<f4")
        want = (block + fade) * 3
        if out.size != want:
            raise RuntimeError("bad response size: got %d samples, want %d" % (out.size, want))
        return out


# --------------------------------------------------------------------------- #
# main client
# --------------------------------------------------------------------------- #
class RVCClient:
    def __init__(self, args):
        self.args = args
        self.url = args.url
        self.in_dev = args.in_dev
        self.out_dev = args.out_dev
        self.monitor = args.monitor
        self.gain = float(args.gain)
        self.target_buffer = float(args.target_buffer)
        self.timeout = float(args.timeout)

        self.net = NetClient(self.url, self.timeout)
        self.info = None
        self.ctx = 0
        self.block = 0
        self.fade = 0
        self.block48 = 0
        self.ctx48 = 0

        self.in_q = collections.deque()
        self.in_lock = threading.Lock()
        self.out_q = collections.deque()
        self.out_lock = threading.Lock()
        self.buffered = 0
        self.primed = False
        self.underruns = 0
        self.overruns = 0
        # optional "hear yourself" monitor path (plays the converted voice to the
        # default output device as well, keeping CABLE Input for the game)
        self.monitor_thru = bool(args.monitor_thru)
        self.monitor_gain = float(args.monitor_gain)
        # input conditioning: typical headset mics are quiet (-49 dBFS speech in
        # the reference calibration) and pick up 50/150 Hz mains hum and fan
        # noise.  Chain: high-pass hum -> speech-band energy -> adaptive
        # noise-floor gate (true silence when nobody talks) -> auto-gain speech.
        # Sensitivity presets: low = least sensitive (fewest false triggers),
        # medium = balanced default, high = catches very quiet speech.
        self.in_hp = float(getattr(args, "in_hp", 120.0))
        self.in_agc = not getattr(args, "no_in_agc", False)
        presets = {
            "low": dict(target=0.035, max=4.0, gate=0.0016, mult=3.5, hang=0.10),
            "medium": dict(target=0.040, max=6.0, gate=0.0010, mult=3.0, hang=0.12),
            "high": dict(target=0.050, max=10.0, gate=0.0006, mult=2.2, hang=0.15),
        }
        prof = presets.get(getattr(args, "input_profile", "medium"), presets["medium"])

        def _pick(name, key):
            v = getattr(args, name, None)
            return float(v) if v is not None else float(prof[key])

        self.in_agc_target = _pick("in_agc_target", "target")
        self.in_agc_max = _pick("in_agc_max", "max")
        self.in_gate = _pick("in_gate", "gate")
        self.gate_mult = _pick("gate_mult", "mult")
        self.gate_hang = _pick("gate_hangover", "hang")
        self.denoise = not getattr(args, "no_denoise", False)
        self.agc_gain = 1.0
        self._hp_zi = None
        self._sp_zi = None
        self.raw_in_peak = 0.0
        self.raw_peak = 0.0
        self._noise_hist = collections.deque(maxlen=40)   # 100 ms frames -> 4 s
        self._noise_floor = 0.0
        self._gate_open = False
        self._gate_env = 0.0
        self._gate_hang_left = 0
        self._gate_last_open = 0.0
        self.speech_rms = 0.0
        self.mon_q = collections.deque()
        self.mon_lock = threading.Lock()
        self.mon_buffered = 0
        self.mon_primed = False
        self.mon_underruns = 0
        self.running = True
        self.thread = None
        self.metrics = collections.deque(maxlen=100)
        self.in_peak = 0.0            # atomic-ish peak since last stats tick
        self.last_signal = time.time()
        self.silence_warned = 0.0

    # ---------------- handshake ----------------
    def connect(self):
        info = self.net.wait_ready()
        self.ctx = int(info["ctx_samples"])
        self.block = int(info["block_samples"])
        self.fade = int(info["fade_samples"])
        block_sec = self.block / SR_NET
        if block_sec < 0.1 or block_sec > MAX_BLOCK:
            raise RuntimeError("unsupported server block size: %.2fs" % block_sec)
        # 48k sample counts for this layout (16k * 3)
        self.block48 = self.block * 3
        self.ctx48 = self.ctx * 3
        self.info = info
        print("[client] server ready: block=%.2fs (%d @16k), ctx=%.2fs (%d), fade=%.2fs (%d)" %
              (block_sec, self.block, self.ctx / SR_NET, self.ctx, self.fade / SR_NET, self.fade), flush=True)
        print("[client] server: pitch=%s index_rate=%s protect=%s index_rows=%s index_device=%s providers=%s" %
              (info.get("pitch"), info.get("index_rate"), info.get("protect"),
               info.get("index_rows"), info.get("index_device"), info.get("providers")), flush=True)
        # optional runtime tweak: if the user asked for a different pitch/index rate
        # than the server default, restart is required; just warn.
        if self.args.pitch is not None and abs(float(self.args.pitch) - float(info.get("pitch", 0))) > 1e-6:
            print("[client] WARNING: --pitch=%s differs from server pitch=%s; pass --pitch to the server instead" %
                  (self.args.pitch, info.get("pitch")), flush=True)

    # ---------------- audio callbacks ----------------
    def _cb(self, indata, outdata, frames, t, status):
        if status:
            # xrun etc.; keep going
            if self.args.verbose:
                print("[client] stream status: %s" % (status,), flush=True)
        mono = np.array(indata[:, 0], dtype=np.float32, copy=True)
        with self.in_lock:
            self.in_q.append(mono)
        self._play(outdata, frames)

    def _cb_stream(self, indata, outdata, frames, t, status):
        """Duplex callback: mic is int16 (float32 capture is silent on this
        USB driver), output is float32."""
        if status and self.args.verbose:
            print("[client] stream status: %s" % (status,), flush=True)
        mono = indata[:, 0].astype(np.float32) / 32768.0
        with self.in_lock:
            self.in_q.append(mono)
        self._play(outdata, frames)

    def _in_cb(self, indata, frames, t, status):
        """Input-only callback (unused fallback; kept for reference)."""
        if status and self.args.verbose:
            print("[client] input status: %s" % (status,), flush=True)
        mono = self._condition_input(indata[:, 0].astype(np.float32) / 32768.0)
        pk = float(np.abs(mono).max()) if mono.size else 0.0
        if pk > self.in_peak:
            self.in_peak = pk
        # raw (pre-gate) peak: used to tell "mic is physically silent" from
        # "gate deliberately closed because the room is quiet"
        raw_pk = float(np.abs(indata[:, 0]).max()) / 32768.0 if indata.size else 0.0
        if raw_pk > self.raw_peak:
            self.raw_peak = raw_pk
        if pk > 0.01:
            self.last_signal = time.time()
        with self.in_lock:
            self.in_q.append(mono)

    def _condition_input(self, mono):
        """Clean the mic: kill hum, gate fan/breathing to true silence, auto-gain speech.

        The USB headset mic is very quiet (speech RMS ~0.003 = -49 dBFS), picks
        up 50/150 Hz mains hum and constant fan noise.  RVC happily converts all
        of that into a constant buzz.  Chain:
          1) 2nd-order high-pass at 120 Hz (removes 50/100/150 Hz hum),
          2) speech-band detector (300-3500 Hz): fan/breathing outside the voice
             band does not open the gate,
          3) adaptive noise floor (low percentile of the last ~4 s) + gate with
             0.35 s hangover: when nobody talks the output is EXACT zeros,
          4) auto-gain capped at 12x so the quiet speech reaches RVC's level,
             but the gain drops back to 1x in silence so noise is never boosted.
        """
        if mono.size == 0:
            return mono
        raw_pk = float(np.abs(mono).max())
        if raw_pk > self.raw_in_peak:
            self.raw_in_peak = raw_pk
        out = mono.astype(np.float32, copy=True)
        # 1) high-pass hum + notch mains harmonics (50/100/150/200/250/300 Hz)
        if self.in_hp > 0:
            try:
                from scipy.signal import butter, sosfilt, iirnotch, tf2sos
                if not hasattr(self, "_hp_sos"):
                    self._hp_sos = butter(2, self.in_hp, "hp", fs=SR_IN, output="sos")
                    self._notch_sos = []
                    for hf in (50.0, 100.0, 150.0, 200.0, 250.0, 300.0):
                        if hf < self.in_hp + 40:
                            b, a = iirnotch(hf, 30.0, fs=SR_IN)
                            self._notch_sos.append(tf2sos(b, a))
                if self._hp_zi is None or self._hp_zi.shape[0] != self._hp_sos.shape[0]:
                    self._hp_zi = np.zeros((self._hp_sos.shape[0], 2), dtype=np.float64)
                x = out.astype(np.float64)
                x, self._hp_zi = sosfilt(self._hp_sos, x, zi=self._hp_zi)
                for k, ns in enumerate(getattr(self, "_notch_sos", [])):
                    if not hasattr(self, "_notch_zi"):
                        self._notch_zi = []
                    if len(self._notch_zi) <= k:
                        self._notch_zi.append(np.zeros((ns.shape[0], 2), dtype=np.float64))
                    x, self._notch_zi[k] = sosfilt(ns, x, zi=self._notch_zi[k])
                out = x.astype(np.float32)
            except Exception:  # noqa: BLE001
                pass
        # 2) speech band detector: 300-3500 Hz
        speech_rms = 0.0
        try:
            from scipy.signal import butter, sosfilt
            if not hasattr(self, "_sp_hp"):
                self._sp_hp = butter(2, 300.0, "hp", fs=SR_IN, output="sos")
                self._sp_lp = butter(2, 3500.0, "lp", fs=SR_IN, output="sos")
            if self._sp_zi is None:
                self._sp_zi = [np.zeros((self._sp_hp.shape[0], 2), dtype=np.float64),
                               np.zeros((self._sp_lp.shape[0], 2), dtype=np.float64)]
            x = out.astype(np.float64)
            x, self._sp_zi[0] = sosfilt(self._sp_hp, x, zi=self._sp_zi[0])
            sp, self._sp_zi[1] = sosfilt(self._sp_lp, x, zi=self._sp_zi[1])
            speech_rms = float(np.sqrt((sp.astype(np.float64) ** 2).mean()))
        except Exception:  # noqa: BLE001
            speech_rms = float(np.sqrt((out.astype(np.float64) ** 2).mean()))

        # 3) adaptive noise floor + gate.  Only frames captured while the gate is
        #    CLOSED feed the noise-floor estimate, so continuous speech cannot
        #    raise the floor and close the gate in the middle of a phrase.
        #    Hangover is counted in samples (not wall-clock) so it behaves the
        #    same under callback jitter and in offline simulations.
        if not self._gate_open:
            self._noise_hist.append(speech_rms)
        floor = 0.0
        if len(self._noise_hist) >= 8:
            floor = float(np.percentile(np.asarray(self._noise_hist), 20))
        else:
            floor = float(np.median(self._noise_hist)) if self._noise_hist else 0.0
        threshold = max(self.in_gate, floor * self.gate_mult)
        hang = int(self.gate_hang * SR_IN)
        if speech_rms > threshold:
            self._gate_open = True
            self._gate_hang_left = hang
        elif self._gate_open:
            self._gate_hang_left -= int(mono.size)
            if self._gate_hang_left <= 0:
                self._gate_open = False
        # envelope: instant attack, short release to true silence
        if self._gate_open:
            self._gate_env = 1.0
        else:
            self._gate_env *= 0.35
            if self._gate_env < 0.02:
                self._gate_env = 0.0

        # 4) auto-gain only while the gate is open
        if self.in_agc:
            if self._gate_open and speech_rms > self.in_gate:
                desired = min(self.in_agc_max, self.in_agc_target / max(speech_rms, 1e-6))
                self.agc_gain = self.agc_gain * 0.7 + desired * 0.3
            else:
                self.agc_gain = max(1.0, self.agc_gain * 0.8)
            self.agc_gain = max(1.0, min(self.in_agc_max, self.agc_gain))
        out = out * self.agc_gain * self._gate_env
        out = np.clip(out, -0.95, 0.95)
        self.speech_rms = speech_rms
        self.gate_threshold = threshold
        return out.astype(np.float32)

    def _out_cb(self, outdata, frames, t, status):
        if status and self.args.verbose:
            print("[client] output status: %s" % (status,), flush=True)
        self._play(outdata, frames)

    def _play(self, outdata, frames):
        out = np.zeros(frames, dtype=np.float32)
        got = 0
        with self.out_lock:
            if not self.primed:
                if self.buffered >= int(self.target_buffer * SR_IN):
                    self.primed = True
                    if self.args.verbose:
                        print("[client] playback primed (buffer %.0f ms)" %
                              (1000.0 * self.buffered / SR_IN), flush=True)
            if self.primed:
                while got < frames and self.out_q:
                    blk = self.out_q[0]
                    take = min(frames - got, blk.size)
                    out[got:got + take] = blk[:take]
                    got += take
                    if take == blk.size:
                        self.out_q.popleft()
                    else:
                        self.out_q[0] = blk[take:]
                self.buffered -= got
                if got < frames:
                    self.underruns += 1
                    self.primed = False  # re-prime at target buffer
                    if self.underruns <= 5 or self.underruns % 20 == 0:
                        print("[client] underrun #%d (got %d/%d samples, buffer %d)" %
                              (self.underruns, got, frames, self.buffered), flush=True)
        out = np.clip(out * self.gain, -1.0, 1.0)
        outdata[:, 0] = out
        if outdata.shape[1] > 1:
            outdata[:, 1] = out

    def _mon_cb(self, outdata, frames, t, status):
        """Monitor output callback: plays the converted voice to headphones/speakers."""
        out = np.zeros(frames, dtype=np.float32)
        got = 0
        with self.mon_lock:
            if not self.mon_primed:
                if self.mon_buffered >= int(self.target_buffer * SR_IN):
                    self.mon_primed = True
            if self.mon_primed:
                while got < frames and self.mon_q:
                    blk = self.mon_q[0]
                    take = min(frames - got, blk.size)
                    out[got:got + take] = blk[:take]
                    got += take
                    if take == blk.size:
                        self.mon_q.popleft()
                    else:
                        self.mon_q[0] = blk[take:]
                self.mon_buffered -= got
                if got < frames:
                    self.mon_underruns += 1
                    self.mon_primed = False
        out = np.clip(out * self.monitor_gain, -1.0, 1.0)
        outdata[:, 0] = out
        if outdata.shape[1] > 1:
            outdata[:, 1] = out

    # ---------------- network loop ----------------
    def _reader(self):
        """Consume captured 48k audio -> 16k blocks -> server -> playback queue."""
        in_acc = np.zeros(0, dtype=np.float32)
        hist16 = np.zeros(self.ctx, dtype=np.float32)  # context before next block
        first = True
        prev_tail = None
        x_fade48 = self.fade * 3
        x_fade = self.fade
        t_fade = np.linspace(0.0, 1.0, x_fade48, endpoint=False, dtype=np.float32) if x_fade48 > 0 else None

        while self.running:
            # gather one block @48k
            while in_acc.size < self.block48:
                if not self.running:
                    return
                with self.in_lock:
                    if self.in_q:
                        in_acc = np.concatenate([in_acc, self.in_q.popleft()])
                        continue
                time.sleep(0.003)
            raw68 = in_acc[: self.block48]
            in_acc = in_acc[self.block48:]

            block16 = resample_48k_to_16k(raw68)
            if block16.size < self.block:
                block16 = np.pad(block16, (0, self.block - block16.size))
            block16 = block16[: self.block]

            ctx16 = hist16[-self.ctx:] if self.ctx > 0 else np.zeros(0, dtype=np.float32)
            if ctx16.size < self.ctx:
                ctx16 = np.pad(ctx16, (self.ctx - ctx16.size, 0))
            payload = np.concatenate([ctx16, block16])
            hist16 = np.concatenate([hist16, block16])[-self.ctx:] if self.ctx > 0 else hist16

            t0 = time.perf_counter()
            try:
                seg = self.net.convert(payload, self.ctx, self.block, self.fade)
            except Exception as exc:  # noqa: BLE001
                print("[client] convert failed: %r — reconnecting" % (exc,), flush=True)
                try:
                    self.info = self.net.reconnect()
                except Exception as exc2:  # noqa: BLE001
                    print("[client] reconnect failed: %r" % (exc2,), flush=True)
                    time.sleep(1.0)
                    # keep history continuous; drop this block's audio
                    continue
                # layout might have changed after restart
                try:
                    if (int(self.info["block_samples"]) != self.block or
                            int(self.info["ctx_samples"]) != self.ctx or
                            int(self.info["fade_samples"]) != self.fade):
                        print("[client] server layout changed; restarting client", flush=True)
                        self.running = False
                        return
                except Exception:  # noqa: BLE001
                    pass
                continue
            rtt = time.perf_counter() - t0
            self.metrics.append(rtt)

            # stitch: seg = float32[block + fade] @48k; first fade samples overlap
            # the previous chunk's tail (same input interval).
            if first:
                out = np.array(seg[self.fade * 3: self.fade * 3 + self.block * 3], dtype=np.float32, copy=True)
                first = False
            else:
                out = np.array(seg[: self.block * 3], dtype=np.float32, copy=True)
                if prev_tail is not None and x_fade48 > 0:
                    n = min(x_fade48, out.size, prev_tail.size)
                    out[:n] = prev_tail[-n:] * (1.0 - t_fade[:n]) + out[:n] * t_fade[:n]
            prev_tail = np.array(seg[self.block * 3: self.block * 3 + self.fade * 3], dtype=np.float32, copy=True)
            if out.size < self.block * 3:
                out = np.pad(out, (0, self.block * 3 - out.size))

            with self.out_lock:
                # bound the jitter buffer so latency cannot grow without limit
                # (all terms in seconds -> samples at 48 kHz)
                limit = int((self.target_buffer + self.block / SR_NET * 2.0) * SR_IN)
                if self.buffered + out.size > limit:
                    self.overruns += 1
                    # drop oldest buffered audio to keep latency bounded
                    while self.out_q and self.buffered + out.size > limit:
                        drop = self.out_q.popleft()
                        self.buffered -= drop.size
                self.out_q.append(out)
                self.buffered += out.size

            if self.monitor_thru:
                with self.mon_lock:
                    self.mon_q.append(out.copy())
                    self.mon_buffered += out.size
                    while self.mon_buffered > limit:
                        drop = self.mon_q.popleft()
                        self.mon_buffered -= drop.size

    # ---------------- stats ----------------
    def _stats_loop(self):
        while self.running:
            time.sleep(2.0)
            if not self.running:
                break
            if self.metrics:
                avg = 1000.0 * sum(self.metrics) / len(self.metrics)
                p95 = 1000.0 * float(np.percentile(self.metrics, 95))
            else:
                avg = p95 = 0.0
            with self.out_lock:
                buf = self.buffered
                primed = self.primed
                under = self.underruns
                over = self.overruns
            lat = 1000.0 * (self.block / SR_NET) + 1000.0 * buf / SR_IN + avg
            ipk = self.in_peak
            self.in_peak = 0.0
            rpk = self.raw_peak
            self.raw_peak = 0.0
            silent_for = time.time() - self.last_signal
            note = ""
            if rpk < 0.002 and silent_for > 8.0 and time.time() - self.silence_warned > 20.0:
                self.silence_warned = time.time()
                note = (" | [mic] NO SIGNAL for %.0f s (raw peak %.4f) - microphone is silent! "
                        "Check the physical mute switch / Windows mic privacy / device" % (silent_for, rpk))
            print("[client] rtt+infer avg %.0f ms p95 %.0f ms | buffer %.0f ms | est. latency ~%.0f ms | "
                  "in_peak %.3f raw %.3f gate %s | underruns %d overruns %d%s%s" %
                  (avg, p95, 1000.0 * buf / SR_IN, lat, ipk, rpk,
                   "open" if self._gate_open else "closed",
                   under, over, "" if primed else " (buffering)", note), flush=True)

    # ---------------- main ----------------
    def run(self) -> int:
        self.connect()
        in_idx, in_name = resolve_device(self.in_dev, "input")
        out_dev = None if self.monitor else self.out_dev
        out_idx, out_name = resolve_device(out_dev, "output")
        print("[client] input : %s" % in_name, flush=True)
        print("[client] output: %s%s" % (out_name, " (monitor)" if self.monitor else ""), flush=True)
        print("[client] target buffer %.2fs, block %.2fs, ctx %.2fs, fade %.2fs" %
              (self.target_buffer, self.block / SR_NET, self.ctx / SR_NET, self.fade / SR_NET), flush=True)

        # 100 ms I/O blocks; resampling to 16k happens in the reader thread.
        # Separate input and output streams are used on purpose: a single
        # full-duplex sd.Stream silently drops microphone data on several
        # Windows audio drivers (verified on USB headset + VB-Cable).
        in_stream = sd.InputStream(
            device=in_idx,
            samplerate=SR_IN,
            channels=1,
            dtype="int16",
            blocksize=int(SR_IN * 0.1),
            callback=self._in_cb,
        )
        out_stream = sd.OutputStream(
            device=out_idx,
            samplerate=SR_IN,
            channels=2,
            dtype="float32",
            blocksize=int(SR_IN * 0.1),
            callback=self._out_cb,
        )
        self.stream = in_stream
        self.out_stream = out_stream
        self.thread = threading.Thread(target=self._reader, daemon=True)
        st_thread = threading.Thread(target=self._stats_loop, daemon=True)
        in_stream.start()
        out_stream.start()
        # optional "hear yourself": play the converted voice to the default output
        # (headphones/speakers) while CABLE Input keeps feeding the game
        mon_stream = None
        if self.monitor_thru:
            try:
                mon_stream = sd.OutputStream(
                    device=None, samplerate=SR_IN, channels=2, dtype="float32",
                    blocksize=int(SR_IN * 0.1), callback=self._mon_cb)
                mon_stream.start()
                print("[client] monitor: слушаю себя на устройстве по умолчанию "
                      "(gain %.2f); в игру по-прежнему идёт CABLE Input" % self.monitor_gain, flush=True)
            except Exception as exc:  # noqa: BLE001
                print("[client] monitor stream failed: %r" % (exc,), flush=True)
                mon_stream = None
        self.thread.start()
        st_thread.start()
        print("[client] streaming. Ctrl+C to stop.", flush=True)
        try:
            while self.running:
                time.sleep(0.5)
        except KeyboardInterrupt:
            print("[client] stopping...", flush=True)
        finally:
            self.running = False
            for s in (in_stream, out_stream, mon_stream):
                try:
                    if s is not None:
                        s.stop()
                        s.close()
                except Exception:  # noqa: BLE001
                    pass
            try:
                self.thread.join(timeout=2.0)
            except Exception:  # noqa: BLE001
                pass
            try:
                self.net.session.close()
            except Exception:  # noqa: BLE001
                pass
        return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Mic -> RVC server -> virtual cable (48 kHz)")
    ap.add_argument("--url", default=os.environ.get("RVC_URL", ""), help="http://127.0.0.1:8788 or http://host:8765")
    ap.add_argument("--in-dev", default=_default_in_dev())
    ap.add_argument("--out-dev", default=_default_out_dev())
    ap.add_argument("--monitor", action="store_true", help="play to default speakers instead of the virtual cable")
    ap.add_argument("--monitor-thru", action="store_true",
                    help="also play the converted voice to the default output (hear yourself) while keeping CABLE Input")
    ap.add_argument("--monitor-gain", type=float, default=0.8, help="gain for --monitor-thru (default 0.8)")
    ap.add_argument("--in-hp", type=float, default=120.0,
                    help="high-pass the mic at this Hz to remove mains hum (0 disables)")
    ap.add_argument("--no-in-agc", action="store_true",
                    help="disable automatic mic gain (for loud microphones)")
    ap.add_argument("--in-agc-target", type=float, default=None, help="target RMS after auto-gain")
    ap.add_argument("--in-agc-max", type=float, default=None, help="max auto-gain (x)")
    ap.add_argument("--in-gate", type=float, default=None, help="hard minimum speech-band RMS for the gate")
    ap.add_argument("--gate-mult", type=float, default=None,
                    help="gate opens when speech-band RMS > noise_floor * this")
    ap.add_argument("--gate-hangover", type=float, default=None,
                    help="seconds the gate stays open after speech stops")
    ap.add_argument("--input-profile", choices=("low", "medium", "high"), default="medium",
                    help="mic sensitivity preset: low=least sensitive, medium=default, high=quiet speech")
    ap.add_argument("--gain", type=float, default=1.0)
    ap.add_argument("--target-buffer", type=float, default=0.8,
                    help="playback cushion in seconds (0.6-1.0 recommended; default 0.8)")
    ap.add_argument("--timeout", type=float, default=30.0, help="HTTP timeout seconds")
    ap.add_argument("--pitch", type=float, default=None, help="only checked against server (set on server)")
    ap.add_argument("--list-devices", action="store_true")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args(argv)

    if args.list_devices:
        list_devices()
        return 0
    if not args.url:
        ap.error("--url is required (or set RVC_URL); run --list-devices to see devices")
    try:
        return RVCClient(args).run()
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
