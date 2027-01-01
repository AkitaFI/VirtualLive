# -*- coding: utf-8 -*-
"""Smoke test for voice switching, live settings and start/stop stability.

Run from the repo root with the repo runtime Python:

    runtime\\python\\python.exe voice\\tools\\smoke_voice_switch.py
    runtime\\python\\python.exe voice\\tools\\smoke_voice_switch.py --skip-real
    runtime\\python\\python.exe voice\\tools\\smoke_voice_switch.py --fast

Sections
--------
A. train_manager.sync_and_switch_voice against a fake HTTP server:
   fast path (already on voice), bounded timeout + retry, non-retryable 4xx,
   retry-then-success, in-flight `switching` wait, verify failure.
B. VoiceTab coalescing: selecting a second voice while a switch is running
   must apply the latest selection (not drop it); a failed switch must clear
   the "Switching voice…" status with a clear reason.
C. VoiceTab watchdog `switching` grace: /health with switching=true is OK;
   a timed-out probe shortly after a switch started is not a failover; after
   the grace window a dead server still fails over.
D. VoiceTab live settings: /config is pushed off the UI thread and coalesced;
   `_job` stays in sync so a device-change client restart does not revert
   gain/NR/buffer; a default-device UI value does not look like a change.
E. VoiceTab start/stop/restart with a fake client: Stop during bringup,
   rapid Stop->Start (old runner must not clobber the new run), repeated
   cycles, and no orphan client process left behind.
F. Real local server (skipped when voices/models are missing): boot girl_1,
   switch girl_1 -> girl_2 -> man_1 via sync_and_switch_voice, poll /health
   concurrently (must stay responsive, switching=true), apply /config and
   verify immediately, concurrent switch requests (latest wins), repeated
   switches without OOM/RSS growth, and a short /convert benchmark.

Exit code 0 = all checks passed.  Real-server timings are printed for the
release notes; they are informational (bounded by generous limits).
"""
from __future__ import annotations

import argparse
import http.server
import json
import os
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
VOICE_DIR = os.path.dirname(HERE)
WS = os.path.dirname(VOICE_DIR)
if VOICE_DIR not in sys.path:
    sys.path.insert(0, VOICE_DIR)

VOICES_DIR = os.path.join(VOICE_DIR, "voices")
MODELS_DIR = os.path.join(WS, "cloud-pack", "voice")
SERVER_PY = os.path.join(VOICE_DIR, "server_streaming.py")

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, fn):
    try:
        detail = fn()
        RESULTS.append((name, True, "" if detail is None else str(detail)))
        print("  PASS  %s%s" % (name, (" — " + str(detail)) if detail else ""), flush=True)
        return True
    except Exception as e:  # noqa: BLE001
        tb = traceback.format_exc()
        RESULTS.append((name, False, "%r" % (e,)))
        print("  FAIL  %s: %r" % (name, e), flush=True)
        print(tb, flush=True)
        return False


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def http_json(url: str, timeout: float = 5.0, method: str = "GET", body: bytes | None = None):
    headers = {"Connection": "close"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, method=method, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", "replace")
        return r.status, json.loads(raw)


def wait_until(pred, timeout: float, root=None, interval: float = 0.05) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        if root is not None:
            try:
                root.update()
            except Exception:  # noqa: BLE001
                pass
        try:
            if pred():
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(interval)
    return False


# --------------------------------------------------------------------------- #
# Fake HTTP server for sync_and_switch_voice / /config tests
# --------------------------------------------------------------------------- #
class FakeVoiceState:
    def __init__(self):
        self.reset()

    def reset(self):
        self.voice = "girl_1"
        self.ready = True
        self.switching = False
        self.target = ""
        self.switch_error = ""
        self.posts = 0
        self.post_mode = "ok"        # ok | timeout | http500 | badjson | slow_ok | switch_inflight | verify_fail
        self.post_delay = 0.0
        self.configs = []
        self.config_delay = 0.0
        self.config_fail = False
        self.lock = threading.Lock()


def start_fake_server(state: FakeVoiceState):
    port = free_port()

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, obj, code=200):
            data = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                self.wfile.write(data)
            except Exception:  # noqa: BLE001
                pass

        def do_GET(self):
            p = urllib.parse.urlparse(self.path)
            if p.path == "/health":
                with state.lock:
                    self._send({"ok": True, "ready": state.ready, "voice": state.voice,
                                "switching": state.switching, "switch_target": state.target,
                                "switch_error": state.switch_error})
                return
            self._send({"ok": False, "error": "not found"}, 404)

        def do_POST(self):
            p = urllib.parse.urlparse(self.path)
            n = int(self.headers.get("Content-Length", "0") or 0)
            body = self.rfile.read(n) if n else b""
            if p.path == "/voice":
                vid = urllib.parse.parse_qs(p.query).get("id", [""])[0]
                with state.lock:
                    state.posts += 1
                    mode = state.post_mode
                    delay = state.post_delay
                if mode == "timeout":
                    time.sleep(max(delay, 5.0))
                    self._send({"ok": True, "voice": vid})
                    return
                if mode == "http500":
                    self._send({"ok": False, "error": "simulated server failure"}, 500)
                    return
                if mode == "badjson":
                    data = b"not-json"
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if mode == "switch_inflight":
                    with state.lock:
                        state.switching = True
                        state.target = vid
                    time.sleep(delay or 0.8)
                    with state.lock:
                        state.voice = vid
                        state.switching = False
                    self._send({"ok": True, "voice": vid, "name": vid, "switch_sec": delay or 0.8})
                    return
                if mode == "verify_fail":
                    # server claims ok but /health keeps the old voice
                    self._send({"ok": True, "voice": vid, "name": vid, "switch_sec": 0.0})
                    return
                if mode == "slow_ok":
                    time.sleep(delay or 0.3)
                with state.lock:
                    state.voice = vid
                    state.switching = False
                self._send({"ok": True, "voice": vid, "name": vid, "switch_sec": delay or 0.0})
                return
            if p.path == "/config":
                with state.lock:
                    delay = state.config_delay
                    fail = state.config_fail
                if delay:
                    time.sleep(delay)
                if fail:
                    self._send({"ok": False, "error": "config failed"}, 500)
                    return
                try:
                    payload = json.loads(body.decode("utf-8") or "{}")
                except Exception:  # noqa: BLE001
                    payload = {}
                with state.lock:
                    state.configs.append(payload)
                self._send({"ok": True, "pitch": payload.get("pitch"),
                            "index_rate": payload.get("index_rate"),
                            "protect": payload.get("protect")})
                return
            self._send({"ok": False, "error": "not found"}, 404)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, "http://127.0.0.1:%d" % port


# --------------------------------------------------------------------------- #
# A. train_manager.sync_and_switch_voice (fake server)
# --------------------------------------------------------------------------- #
def test_train_manager_fake(state: FakeVoiceState, base: str, tm, env_saved: dict):
    def t_fast_path():
        state.reset()
        t0 = time.time()
        ok = tm.sync_and_switch_voice("girl_1", base, 0, log=lambda m: None)
        dt = time.time() - t0
        assert ok is True
        assert state.posts == 0, "fast path must not POST /voice (posts=%d)" % state.posts
        assert dt < 1.0, "fast path took %.2fs" % dt
        return "already on voice -> %.2fs, 0 POSTs" % dt
    check("sync_and_switch_voice fast path (no reload)", t_fast_path)

    def t_timeout_retry_bounded():
        state.reset()
        state.post_mode = "timeout"
        state.post_delay = 5.0
        os.environ["RVC_SWITCH_TIMEOUT"] = "0.8"
        os.environ["RVC_SWITCH_RETRIES"] = "1"
        os.environ["RVC_SWITCH_READY_WAIT"] = "0.3"
        logs = []
        t0 = time.time()
        ok = tm.sync_and_switch_voice("girl_2", base, 0, log=logs.append)
        dt = time.time() - t0
        assert ok is False, "timeout must return False"
        assert state.posts == 2, "expected 1 retry (2 POSTs), got %d" % state.posts
        assert dt < 6.0, "not bounded: %.1fs" % dt
        joined = "\n".join(logs)
        assert "stage=post" in joined and "FAILED" in joined, joined
        assert "retry" in joined.lower(), joined
        return "bounded fail in %.1fs, posts=%d, stage logged" % (dt, state.posts)
    check("sync_and_switch_voice bounded timeout + one retry", t_timeout_retry_bounded)

    def t_404_not_retried():
        state.reset()
        state.post_mode = "http500"
        os.environ["RVC_SWITCH_TIMEOUT"] = "2.0"
        os.environ["RVC_SWITCH_RETRIES"] = "1"
        # 500 is retryable; use a real 4xx via a separate tiny handler:
        # switch_voice raises LookupError -> 404 on the real server; here we
        # simulate with the fake by monkeypatching tm._post_voice_once once.
        orig = tm._post_voice_once
        try:
            calls = []

            def fake_post(url, vid, timeout):
                calls.append((vid, timeout))
                return False, 404, "voice not found: 'nope'"
            tm._post_voice_once = fake_post
            logs = []
            ok = tm.sync_and_switch_voice("nope", base, 0, log=logs.append)
            assert ok is False
            assert len(calls) == 1, "4xx must not be retried (calls=%d)" % len(calls)
            assert "not retryable" in "\n".join(logs), logs
        finally:
            tm._post_voice_once = orig
        return "404 -> 1 POST, no retry"
    check("sync_and_switch_voice 4xx is not retried", t_404_not_retried)

    def t_retry_then_success():
        state.reset()
        state.post_mode = "http500"
        orig = tm._post_voice_once
        try:
            real = tm._post_voice_once
            seq = [0]

            def flaky(url, vid, timeout):
                seq[0] += 1
                if seq[0] == 1:
                    state.posts += 1
                    return False, 500, "simulated transient error"
                state.posts += 1
                state.voice = vid
                return True, 200, {"ok": True, "voice": vid, "switch_sec": 0.1}
            tm._post_voice_once = flaky
            os.environ["RVC_SWITCH_TIMEOUT"] = "2.0"
            os.environ["RVC_SWITCH_RETRIES"] = "1"
            logs = []
            ok = tm.sync_and_switch_voice("man_1", base, 0, log=logs.append)
            assert ok is True, "retry after 500 must succeed"
            assert seq[0] == 2, seq
            assert state.voice == "man_1"
            assert "retry" in "\n".join(logs).lower()
        finally:
            tm._post_voice_once = orig
        return "500 -> retry -> ok, health verified"
    check("sync_and_switch_voice retries once on server 5xx", t_retry_then_success)

    def t_inflight_wait():
        state.reset()
        state.post_mode = "switch_inflight"
        state.post_delay = 0.6
        state.switching = True
        state.target = "girl_2"
        # someone else is already loading girl_2: our helper must wait for it
        # (no second load) and return True once /health confirms.
        os.environ["RVC_SWITCH_TIMEOUT"] = "5.0"
        os.environ["RVC_SWITCH_RETRIES"] = "1"

        def finish():
            time.sleep(0.7)
            with state.lock:
                state.voice = "girl_2"
                state.switching = False
        threading.Thread(target=finish, daemon=True).start()
        t0 = time.time()
        ok = tm.sync_and_switch_voice("girl_2", base, 0, log=lambda m: None)
        dt = time.time() - t0
        assert ok is True, "in-flight switch must be waited for"
        assert state.posts == 0, "must not POST while the same voice is already loading"
        assert dt < 3.0, dt
        return "waited for in-flight load %.2fs, 0 extra POSTs" % dt
    check("sync_and_switch_voice waits for in-flight load", t_inflight_wait)

    def t_verify_failure():
        state.reset()
        state.post_mode = "verify_fail"
        os.environ["RVC_SWITCH_TIMEOUT"] = "1.0"   # verify window as well
        os.environ["RVC_SWITCH_RETRIES"] = "0"
        logs = []
        t0 = time.time()
        ok = tm.sync_and_switch_voice("girl_2", base, 0, log=logs.append)
        dt = time.time() - t0
        assert ok is False
        assert dt < 4.0, "verify loop not bounded: %.1fs" % dt
        assert "stage=verify" in "\n".join(logs), logs
        return "verify mismatch reported in %.2fs with stage" % dt
    check("sync_and_switch_voice reports verify failure (bounded)", t_verify_failure)

    def t_not_ready():
        state.reset()
        state.ready = False
        os.environ["RVC_SWITCH_READY_WAIT"] = "0.4"
        logs = []
        t0 = time.time()
        ok = tm.sync_and_switch_voice("girl_2", base, 0, log=logs.append)
        dt = time.time() - t0
        assert ok is False
        assert dt < 3.0, dt
        assert "not-ready" in "\n".join(logs), logs
        return "not-ready reported in %.2fs" % dt
    check("sync_and_switch_voice reports server not ready", t_not_ready)

    for k, v in env_saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


# --------------------------------------------------------------------------- #
# B/C/D/E. VoiceTab (headless CTk)
# --------------------------------------------------------------------------- #
def make_tab(voice_tab, root):
    tab = voice_tab.VoiceTab(root)
    tab.pack(fill="both", expand=True)
    for _ in range(8):
        root.update()
        time.sleep(0.03)
    return tab


def test_tab_switching(voice_tab, tm, root, state: FakeVoiceState, base: str):
    tab = make_tab(voice_tab, root)

    # ---- B1: coalescing ----
    def t_coalesce():
        tab._voice_ids = ["girl_1", "girl_2", "man_1"]
        tab.voices = [{"id": v, "name": v} for v in tab._voice_ids]
        tab.voice_box.configure(values=tab._voice_ids)
        tab.active_voice = "girl_1"
        tab._wanted_voice = "girl_1"
        calls = []
        first_started = threading.Event()
        release = threading.Event()
        orig = tm.sync_and_switch_voice
        real_voice = {"girl_1": "girl_1"}

        def fake_sync(vid, url, acc, log=None):
            calls.append(vid)
            if log:
                log("[fake] switching -> %s" % vid)
            if vid == "girl_2":
                first_started.set()
                release.wait(timeout=5.0)
            real_voice["cur"] = vid
            return True
        tm.sync_and_switch_voice = fake_sync
        tab._running_server = lambda: base
        tab._server_voice = lambda url=None: real_voice.get("cur", "girl_1")
        tab.running = True
        try:
            tab.voice_box.current(1)  # girl_2
            tab._on_voice_selected()
            assert first_started.wait(timeout=3.0), "first switch did not start"
            # user picks man_1 while girl_2 is still in flight
            tab.voice_box.current(2)
            tab._on_voice_selected()
            assert tab._wanted_voice == "man_1", tab._wanted_voice
            release.set()
            ok = wait_until(lambda: not tab.switching_voice and calls[-1:] == ["man_1"], 6.0, root)
            assert ok, "latest selection not applied; calls=%r switching=%r" % (calls, tab.switching_voice)
            assert calls == ["girl_2", "man_1"], calls
            assert real_voice["cur"] == "man_1", real_voice
            return "calls=%r (latest selection applied, not dropped)" % (calls,)
        finally:
            tm.sync_and_switch_voice = orig
            tab.running = False
            tab.switching_voice = False
    check("VoiceTab coalesces selections during a switch", t_coalesce)

    # ---- B2: failure clears status with a reason ----
    def t_fail_status():
        tab._voice_ids = ["girl_1", "girl_2", "man_1"]
        tab.voices = [{"id": v, "name": v} for v in tab._voice_ids]
        tab.voice_box.configure(values=tab._voice_ids)
        tab.active_voice = "man_1"
        tab._wanted_voice = "man_1"
        orig = tm.sync_and_switch_voice
        tm.sync_and_switch_voice = lambda vid, url, acc, log=None: False
        tab._running_server = lambda: base
        tab._server_voice = lambda url=None: "man_1"
        tab.running = True
        try:
            tab.voice_box.current(1)  # girl_2
            tab._on_voice_selected()
            ok = wait_until(lambda: not tab.switching_voice, 4.0, root)
            assert ok, "worker did not finish"
            for _ in range(5):
                root.update()
                time.sleep(0.05)
            pair = getattr(tab, "_status_pair", None) or ("", "")
            text = " ".join(pair).lower()
            assert "переключаю" not in text and "switching voice" not in text, text
            assert "не удалось" in text or "could not" in text, text
            assert "man_1" in text, "status must say what the server actually runs: %r" % (pair,)
            return "status=%r" % (pair,)
        finally:
            tm.sync_and_switch_voice = orig
            tab.running = False
            tab.switching_voice = False
    check("VoiceTab failed switch clears status with reason", t_fail_status)

    # ---- C: watchdog switching grace ----
    def t_watchdog_grace():
        import watchdog as wd
        import colab_runtime as wc_local  # module-level import happens in main()
        saved = (tab._watchdog_health, tab._last_switching,
                 getattr(tab, "_last_switching_ts", 0.0),
                 wc_local.tunnel_listening, voice_tab.WATCHDOG_FAIL_THRESHOLD)
        orig_hh = tab._watchdog_health
        orig_ok = tab._health_ok
        try:
            wc_local.tunnel_listening = lambda port=8788: True
            voice_tab.WATCHDOG_FAIL_THRESHOLD = 3
            tab._last_switching = False
            # 1) switching=true -> OK even with fails=2
            tab._watchdog_health = lambda url, alive: {"ok": True, "ready": True,
                                                       "switching": True, "switch_target": "girl_2",
                                                       "voice": "girl_1"}
            d, f = tab._watchdog_tick(voice_tab.CLOUD_URL, True, 2, False)
            assert d == "ok" and f == 0, (d, f)
            # 2) probe times out just after a switch started -> still OK (grace)
            tab._watchdog_health = lambda url, alive: None
            d2, f2 = tab._watchdog_tick(voice_tab.CLOUD_URL, True, 0, False)
            assert d2 == "ok" and f2 == 0, "grace must not fail over: %r" % ((d2, f2),)
            # 3) after the grace window a dead server still fails over
            tab._last_switching_ts = time.time() - (voice_tab.SWITCH_GRACE + 5.0)
            d3, f3 = tab._watchdog_tick(voice_tab.CLOUD_URL, True, 2, False)
            assert d3 == "failover", "expired grace must fail over: %r" % ((d3, f3),)
            # 4) normal healthy payload without switching -> OK
            tab._last_switching = False
            tab._watchdog_health = lambda url, alive: {"ok": True, "ready": True, "voice": "girl_1"}
            d4, f4 = tab._watchdog_tick(voice_tab.CLOUD_URL, True, 0, False)
            assert d4 == "ok" and f4 == 0, (d4, f4)
            # 5) legacy boolean patch of _health_ok still honoured
            del tab._watchdog_health
            try:
                tab._health_ok = lambda url: True
                d5, f5 = tab._watchdog_tick(voice_tab.CLOUD_URL, True, 0, False)
                assert d5 == "ok" and f5 == 0, (d5, f5)
            finally:
                tab._watchdog_health = orig_hh
                tab._health_ok = orig_ok
            return "switching->OK, grace->OK, expired->failover, legacy _health_ok->OK"
        finally:
            (tab._watchdog_health, tab._last_switching, tab._last_switching_ts,
             wc_local.tunnel_listening, voice_tab.WATCHDOG_FAIL_THRESHOLD) = saved
            tab._health_ok = orig_ok
    check("VoiceTab watchdog switching grace", t_watchdog_grace)

    # ---- D: live settings ----
    def t_live_settings():
        state.reset()
        state.config_delay = 1.0
        tab._running_server = lambda: base
        tab.control_path = os.path.join(tempfile.gettempdir(), "vl_smoke_control_%d.json" % os.getpid())
        tab._job = {"mic": "micA", "out": "outA", "buf": "0.80", "sens": "низкая",
                    "out_gain": 0.7, "mic_gain": 1.0, "monitor": False,
                    "pitch": 12.0, "index_rate": 1.0, "protect": 0.33, "nr": 0.6,
                    "mode": "local", "voice": "girl_1"}
        tab.running = True
        tab._last_cfg_applied = None
        tab.restart_client_request.clear()
        try:
            # UI must not block on a slow /config (1.0 s)
            tab.pitch_slider.set(5.0)
            t0 = time.time()
            tab._apply_live_settings()
            ui_dt = time.time() - t0
            assert ui_dt < 0.45, "UI thread blocked %.2fs in _apply_live_settings" % ui_dt
            ok = wait_until(lambda: any(abs((c.get("pitch") or 0) - 5.0) < 0.01 for c in state.configs), 4.0, root)
            assert ok, "config not pushed: %r" % (state.configs,)
            # coalescing: two quick changes -> latest wins, no UI block
            state.config_delay = 0.4
            tab.pitch_slider.set(6.0)
            tab._apply_live_settings()
            tab.pitch_slider.set(7.5)
            tab._apply_live_settings()
            ok = wait_until(lambda: state.configs and abs((state.configs[-1].get("pitch") or 0) - 7.5) < 0.01, 4.0, root)
            assert ok, "latest config not applied: %r" % (state.configs[-3:],)
            # _job live sync: gain/nr change must not restart the client but must
            # update _job so a later device restart keeps the new values
            tab.restart_client_request.clear()
            tab.mic_gain_slider.set(2.0)
            tab.nr_slider.set(0.2)
            tab.buf_slider.set(1.2)
            t0 = time.time()
            tab._apply_live_settings()
            assert time.time() - t0 < 0.45
            assert abs(tab._job["mic_gain"] - 2.0) < 1e-6, tab._job["mic_gain"]
            assert abs(tab._job["nr"] - 0.2) < 1e-6, tab._job["nr"]
            assert abs(float(tab._job["buf"]) - 1.2) < 1e-6, tab._job["buf"]
            assert not tab.restart_client_request.is_set(), "gain change must not restart client"
            # device change -> restart requested; _job updated; new gain kept
            tab.mic_var.set("micB")
            tab._apply_live_settings()
            assert tab.restart_client_request.is_set(), "device change must request client restart"
            assert tab._job["mic"] == "micB", tab._job["mic"]
            assert abs(tab._job["mic_gain"] - 2.0) < 1e-6, "job gain reverted: %r" % (tab._job,)
            assert abs(tab._job["nr"] - 0.2) < 1e-6
            # empty UI device (OS default) resolving to the current effective one
            # must not be treated as a change -> no restart loop
            tab.restart_client_request.clear()
            tab.mic_var.set("micB")
            tab._apply_live_settings()
            assert not tab.restart_client_request.is_set(), "unchanged device must not restart"
            return "UI %.2fs; coalesced to latest; _job synced; no false restart" % ui_dt
        finally:
            tab.running = False
            tab.restart_client_request.clear()
            tab._last_cfg_applied = None
    check("VoiceTab live settings: async /config, coalescing, _job sync", t_live_settings)

    return tab


# --------------------------------------------------------------------------- #
# E. start/stop/restart with a fake client
# --------------------------------------------------------------------------- #
def test_start_stop(voice_tab, root):
    tab = make_tab(voice_tab, root)
    procs = []
    local_calls = []

    def fake_local_up():
        local_calls.append(time.time())
        return True

    def fake_start_client(url):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
        procs.append(p)
        tab.client_proc = p
        return p

    tab._local_up = fake_local_up
    tab._start_client = fake_start_client
    tab._ensure_server_voice = lambda url, vid, cloud: None
    tab._running_server = lambda: ""     # keep the config worker away from real servers
    tab._health_ok = lambda url: True    # reuse_server check
    os.environ["VL_NO_CLIENT_SWEEP"] = "1"
    tab._load_mode("local")
    tab.control_path = os.path.join(tempfile.gettempdir(), "vl_smoke_ctl_%d.json" % os.getpid())
    try:
        # 1) normal start -> client runs
        tab.start()
        assert wait_until(lambda: tab.client_proc is not None and tab.client_proc.poll() is None, 6.0, root), "client did not start"
        assert tab.running is True
        p1 = tab.client_proc
        assert p1.pid in [p.pid for p in procs]
        # 2) stop -> client dead, running cleared, fast
        t0 = time.time()
        tab.stop()
        stop_dt = time.time() - t0
        assert stop_dt < 2.0, "stop() blocked %.2fs on the UI thread" % stop_dt
        assert tab.running is False
        assert wait_until(lambda: p1.poll() is not None, 3.0, root), "client orphaned after stop"
        # 3) rapid Stop -> Start: old runner must not clobber the new one
        tab.start()
        assert wait_until(lambda: tab.client_proc is not None and tab.client_proc.poll() is None, 6.0, root)
        p2 = tab.client_proc
        assert p2 is not p1
        tab.stop()
        tab.start()
        assert wait_until(lambda: tab.client_proc is not None and tab.client_proc is not p2
                          and tab.client_proc.poll() is None, 6.0, root), "new client did not start after stop->start"
        p3 = tab.client_proc
        assert wait_until(lambda: p2.poll() is not None, 3.0, root), "previous client orphaned"
        time.sleep(0.6)
        for _ in range(8):
            root.update()
            time.sleep(0.05)
        assert tab.running is True, "stale runner clobbered the new run (running=%s)" % tab.running
        assert tab.client_proc is p3 and p3.poll() is None, "new client was killed by a stale runner"
        # 4) repeated cycles do not leave running stuck / orphans
        for i in range(3):
            tab.stop()
            assert wait_until(lambda: tab.running is False, 2.0, root)
            tab.start()
            assert wait_until(lambda: tab.client_proc is not None and tab.client_proc.poll() is None, 6.0, root), "cycle %d start failed" % i
            cur = tab.client_proc
            tab.stop()
            assert wait_until(lambda: cur.poll() is not None, 3.0, root), "cycle %d orphan" % i
        # 5) Stop during bringup: aborts promptly, no client spawned
        gate = threading.Event()
        before = len(procs)
        orig_local = tab._local_up

        def blocking_local():
            local_calls.append(time.time())
            gate.wait(timeout=8.0)
            return True
        tab._local_up = blocking_local
        tab.start()
        assert wait_until(lambda: len(local_calls) > 0, 4.0, root)
        t0 = time.time()
        tab.stop()
        stop_dt2 = time.time() - t0
        assert stop_dt2 < 2.0, stop_dt2
        gate.set()
        time.sleep(1.0)
        for _ in range(10):
            root.update()
            time.sleep(0.05)
        assert len(procs) == before, "client spawned after Stop during bringup"
        assert tab.running is False
        assert tab.client_proc is None
        tab._local_up = orig_local
        # cleanup any live fakes
        for p in procs:
            if p.poll() is None:
                try:
                    p.kill()
                except Exception:  # noqa: BLE001
                    pass
        alive = [p.pid for p in procs if p.poll() is None]
        assert not alive, "orphan fake clients: %r" % alive
        return ("stop %.0f ms; rapid restart ok; 3 cycles ok; stop-during-bringup aborted; %d fake clients, 0 orphans"
                % (stop_dt * 1000, len(procs)))
    finally:
        try:
            tab.stop()
        except Exception:  # noqa: BLE001
            pass
        for p in procs:
            if p.poll() is None:
                try:
                    p.kill()
                except Exception:  # noqa: BLE001
                    pass
        os.environ.pop("VL_NO_CLIENT_SWEEP", None)


# --------------------------------------------------------------------------- #
# F. real local server
# --------------------------------------------------------------------------- #
def voices_ready() -> bool:
    need_models = ("contentvec.onnx", "rmvpe.onnx", "mel_basis.npy")
    if not all(os.path.isfile(os.path.join(MODELS_DIR, f)) for f in need_models):
        return False
    for vid in ("girl_1", "girl_2", "man_1"):
        d = os.path.join(VOICES_DIR, vid)
        if not (os.path.isfile(os.path.join(d, "voice.onnx")) and os.path.isfile(os.path.join(d, "index.npy"))):
            return False
    return True


def test_real_server(tm, fast: bool = False):
    if not voices_ready():
        return "skipped: voices/models missing (%s / %s)" % (VOICES_DIR, MODELS_DIR)
    port = free_port()
    base = "http://127.0.0.1:%d" % port
    logp = os.path.join(VOICE_DIR, "logs", "smoke_voice_switch_server_%d.log" % os.getpid())
    os.makedirs(os.path.dirname(logp), exist_ok=True)
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["RVC_THREADS"] = str(min(os.cpu_count() or 4, 8))
    env.pop("RVC_DEVICE", None)
    env.pop("RVC_PROVIDERS", None)
    lf = open(logp, "w", encoding="utf-8", errors="replace")
    proc = subprocess.Popen(
        [sys.executable, "-u", SERVER_PY, "--port", str(port),
         "--voices-dir", VOICES_DIR, "--models-dir", MODELS_DIR,
         "--voice", "girl_1", "--threads", env["RVC_THREADS"]],
        stdout=lf, stderr=subprocess.STDOUT, env=env)
    rss0 = None
    try:
        t0 = time.time()
        boot_info = None
        while time.time() - t0 < 150:
            if proc.poll() is not None:
                raise RuntimeError("server died during boot; log=%s" % logp)
            try:
                _, h = http_json(base + "/health", timeout=1.5)
                if h.get("ready"):
                    boot_info = h
                    break
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.25)
        assert boot_info is not None, "server not ready in 150 s; log=%s" % logp
        boot_s = time.time() - t0
        info = boot_info
        providers = info.get("providers") or []
        assert info.get("voice") == "girl_1", info.get("voice")
        assert "switching" in info, "/health must expose switching"
        # mark and measure RSS
        try:
            import psutil
            rss0 = psutil.Process(proc.pid).memory_info().rss
        except Exception:  # noqa: BLE001
            rss0 = None
        print("  [real] boot %.2fs voice=%s providers=%s threads=%s rss=%s"
              % (boot_s, info.get("voice"), providers, info.get("threads"),
                 ("%.0fMB" % (rss0 / 1e6)) if rss0 else "?"), flush=True)

        # concurrent /health poller (same 4 s timeout as the watchdog)
        stop = threading.Event()
        polls = []          # (dt, ok, switching, voice)

        def poller():
            while not stop.is_set():
                t = time.perf_counter()
                try:
                    _, hh = http_json(base + "/health", timeout=4.0)
                    polls.append((time.perf_counter() - t, True, bool(hh.get("switching")), hh.get("voice")))
                except Exception as e:  # noqa: BLE001
                    polls.append((time.perf_counter() - t, False, repr(e)[:60], ""))
                time.sleep(0.1)

        pth = threading.Thread(target=poller, daemon=True)
        pth.start()
        switches = []
        try:
            for vid in ("girl_2", "man_1"):
                logs = []
                t = time.time()
                ok = tm.sync_and_switch_voice(vid, base, 0, log=logs.append)
                dt = time.time() - t
                switches.append((vid, dt, ok))
                assert ok, "switch to %s failed; logs:\n%s" % (vid, "\n".join(logs))
                _, h = http_json(base + "/health")
                assert h.get("voice") == vid and not h.get("switching"), h
                if fast:
                    break
            if not fast:
                # concurrent requests: girl_2 then man_1 shortly after; the
                # latest selection must win and both calls must finish.
                res = {}

                def req(vid, delay):
                    time.sleep(delay)
                    t = time.time()
                    res[vid] = tm.sync_and_switch_voice(vid, base, 0, log=lambda m: None)
                    res[vid + "_sec"] = time.time() - t

                a = threading.Thread(target=req, args=("girl_2", 0.0), daemon=True)
                b = threading.Thread(target=req, args=("man_1", 0.35), daemon=True)
                a.start()
                b.start()
                a.join(timeout=45)
                b.join(timeout=45)
                assert res.get("girl_2") is not None and res.get("man_1") is not None, res
                final_ok = wait_until(lambda: (http_json(base + "/health")[1].get("voice") == "man_1"), 10.0)
                _, h = http_json(base + "/health")
                assert final_ok, "latest selection did not win: %r" % (h.get("voice"),)
                assert not h.get("switching"), h
                print("  [real] concurrent switch -> latest wins (girl_2 %.1fs, man_1 %.1fs)"
                      % (res.get("girl_2_sec", 0), res.get("man_1_sec", 0)), flush=True)
        finally:
            stop.set()
            pth.join(timeout=3)

        okp = [p for p in polls if p[1]]
        badp = [p for p in polls if not p[1]]
        durs = [p[0] for p in okp]
        max_poll = max(durs) if durs else 0.0
        p95 = statistics.quantiles(durs, n=20)[18] if len(durs) > 20 else max_poll
        switching_seen = sum(1 for p in okp if p[2])
        print("  [real] switches: %s" % ", ".join("%s %.2fs" % (v, d) for v, d, _ in switches), flush=True)
        print("  [real] health during switches: %d ok, %d failed, max %.2fs, p95 %.2fs, median %.3fs, switching_seen=%d"
              % (len(okp), len(badp), max_poll, p95, statistics.median(durs) if durs else 0.0, switching_seen), flush=True)
        assert not badp, "health failed during switch: %r" % (badp[:3],)
        assert max_poll < 3.5, "health blocked for %.2fs during a switch" % max_poll
        if not fast:
            assert switching_seen > 0, "no /health poll observed switching=true"
            # switch times must be bounded (DML: ~3-4 s; CPU fallback: ~10 s)
            for vid, dt, _ in switches:
                assert dt < 30.0, "switch %s took %.1fs" % (vid, dt)

        # /config applies immediately (next /health reflects it)
        t = time.time()
        code, cres = http_json(base + "/config", timeout=6.0, method="POST",
                               body=json.dumps({"pitch": 7.0, "index_rate": 0.8, "protect": 0.25}).encode())
        cfg_dt = time.time() - t
        assert code == 200 and cres.get("ok"), cres
        _, h = http_json(base + "/health", timeout=2.0)
        assert abs(h["pitch"] - 7.0) < 1e-6 and abs(h["index_rate"] - 0.8) < 1e-6 and abs(h["protect"] - 0.25) < 1e-6, \
            (h["pitch"], h["index_rate"], h["protect"])
        print("  [real] /config applied in %.0f ms; /health reflects pitch=%.1f index=%.2f protect=%.2f"
              % (cfg_dt * 1000, h["pitch"], h["index_rate"], h["protect"]), flush=True)

        # short /convert benchmark (1 s chunk = 5120 ctx + 8000 block + 480 fade)
        import numpy as np
        rng = np.random.default_rng(1)
        payload = (rng.standard_normal(5120 + 8000) * 0.05).astype("<f4").tobytes()
        conv = []
        for i in range(5):
            t = time.perf_counter()
            req = urllib.request.Request(
                base + "/convert?ctx=5120&block=8000&fade=480", data=payload, method="POST",
                headers={"Content-Type": "application/octet-stream", "Connection": "close"})
            with urllib.request.urlopen(req, timeout=20) as r:
                data = r.read()
            conv.append(time.perf_counter() - t)
            assert len(data) == (8000 + 480) * 3 * 4, "bad /convert reply size: %d" % len(data)
        print("  [real] /convert 0.5 s block (ctx 0.32 s): first %.0f ms, median %.0f ms, max %.0f ms"
              % (conv[0] * 1000, statistics.median(conv) * 1000, max(conv) * 1000), flush=True)
        assert statistics.median(conv) < 3.0, "conversion too slow: %.0f ms" % (statistics.median(conv) * 1000)

        # repeated switches: no error, no runaway RSS
        if not fast:
            for vid in ("girl_1", "girl_2", "man_1", "girl_1"):
                assert tm.sync_and_switch_voice(vid, base, 0, log=lambda m: None), vid
            _, h = http_json(base + "/health")
            assert h.get("voice") == "girl_1" and not h.get("switching"), h
            assert h.get("errors", 0) == 0, "server errors=%s" % h.get("errors")
        rss1 = None
        try:
            import psutil
            rss1 = psutil.Process(proc.pid).memory_info().rss
        except Exception:  # noqa: BLE001
            pass
        rss_txt = "?"
        if rss0 and rss1:
            rss_txt = "%.0fMB -> %.0fMB" % (rss0 / 1e6, rss1 / 1e6)
            assert rss1 < rss0 + 450 * 1024 * 1024, "server RSS grew too much: %s" % rss_txt
        print("  [real] after repeated switches: voice=%s rss=%s" % (h.get("voice"), rss_txt), flush=True)
        return ("boot %.2fs; switch %s; health %d/%d ok max %.2fs; /config %.0f ms; /convert median %.0f ms; rss %s"
                % (boot_s, ", ".join("%s %.2fs" % (v, d) for v, d, _ in switches),
                   len(okp), len(polls), max_poll, cfg_dt * 1000,
                   statistics.median(conv) * 1000, rss_txt))
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except Exception:  # noqa: BLE001
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
        lf.close()
        try:
            txt = open(logp, encoding="utf-8", errors="replace").read()
            if "Traceback" in txt or "[E:onnxruntime" in txt:
                print("  [real] server log has errors (tail):\n" + txt[-1200:], flush=True)
        except Exception:  # noqa: BLE001
            pass
        if os.environ.get("VL_KEEP_SMOKE_LOGS") != "1":
            try:
                os.remove(logp)
            except OSError:
                pass


# --------------------------------------------------------------------------- #
def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-real", action="store_true", help="skip the real local server part")
    ap.add_argument("--skip-tab", action="store_true", help="skip the headless VoiceTab part")
    ap.add_argument("--fast", action="store_true", help="short real-server run (fewer switches)")
    args = ap.parse_args(argv)

    print("== voice switch smoke ==")
    print("python:", sys.executable, sys.version.split()[0])
    print("voice dir:", VOICE_DIR)

    tmp = tempfile.mkdtemp(prefix="vl_sw_smoke_")
    old_env = dict(os.environ)
    root = None
    try:
        # isolate settings / accounts; voices stay real (read-only) for the server
        os.environ["RVC_SETTINGS_PATH"] = os.path.join(tmp, "settings.json")
        os.environ["VL_SETTINGS_PATH"] = os.path.join(tmp, "settings.json")
        os.environ["VL_ACCOUNTS_DIR"] = os.path.join(tmp, "accounts_empty")
        os.makedirs(os.environ["VL_ACCOUNTS_DIR"], exist_ok=True)
        os.environ["VL_VOICES_DIR"] = VOICES_DIR
        os.environ["RVC_VOICES_DIR"] = VOICES_DIR
        os.environ["VL_MODELS_DIR"] = MODELS_DIR
        os.environ["RVC_MODELS_DIR"] = MODELS_DIR
        os.environ["VL_NO_CLIENT_SWEEP"] = "1"
        for mod in ("voices", "colab_runtime", "voice_tab", "settings", "train_manager", "voice_ui"):
            sys.modules.pop(mod, None)

        import train_manager as tm
        import colab_runtime as wc
        state = FakeVoiceState()
        srv, base = start_fake_server(state)

        # ---- A ----
        env_saved = {k: old_env.get(k) for k in
                     ("RVC_SWITCH_TIMEOUT", "RVC_SWITCH_RETRIES", "RVC_SWITCH_READY_WAIT")}
        try:
            print("\n-- A. sync_and_switch_voice (fake server) --", flush=True)
            test_train_manager_fake(state, base, tm, env_saved)
        finally:
            for k in ("RVC_SWITCH_TIMEOUT", "RVC_SWITCH_RETRIES", "RVC_SWITCH_READY_WAIT"):
                if env_saved.get(k) is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = env_saved[k]

        # ---- B/C/D/E ----
        if not args.skip_tab:
            print("\n-- B/C/D/E. VoiceTab (headless) --", flush=True)
            import customtkinter as ctk
            import voice_tab
            root = ctk.CTk()
            root.withdraw()
            test_tab_switching(voice_tab, tm, root, state, base)
            test_start_stop(voice_tab, root)
            try:
                root.destroy()
            except Exception:  # noqa: BLE001
                pass
            root = None

        # ---- F ----
        print("\n-- F. real local server --", flush=True)
        check("real local server: switch/health/config/bench", lambda: test_real_server(tm, fast=args.fast))
        srv.shutdown()
    finally:
        try:
            if root is not None:
                root.destroy()
        except Exception:  # noqa: BLE001
            pass
        os.environ.clear()
        os.environ.update(old_env)
        shutil.rmtree(tmp, ignore_errors=True)

    failed = [r for r in RESULTS if not r[1]]
    print("\n== summary: %d passed, %d failed ==" % (len(RESULTS) - len(failed), len(failed)))
    for name, _ok, detail in failed:
        print("  FAILED: %s — %s" % (name, detail))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
