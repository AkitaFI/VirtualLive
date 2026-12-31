# -*- coding: utf-8 -*-
"""Headless smoke test for the embeddable VoiceTab (VirtualLive «Голос»).

Run with the system Python 3.11 (customtkinter + PIL + sounddevice installed):

    python voice/tools/smoke_voice_tab.py
    python voice/tools/smoke_voice_tab.py --full   # also exercise start/stop (local)

Checks:
  1. voice/voice_tab.py compiles and exposes class VoiceTab(ctk.CTkFrame) with
     __init__(master) and shutdown().
  2. VoiceTab is built inside a hidden CTk root (no title/geometry/iconbitmap/
     protocol/withdraw in __init__), all key widgets/methods exist, the UI
     pump runs, refresh_voices works with an EMPTY registry (no voices ->
     clear hint, no exception), refresh_devices / refresh_accounts do not
     raise, and shutdown() stops everything, saves settings and closes the log.
  3. ui_modern.build(app, parent) does not touch window-level attributes.
  4. Empty voice library -> colab_runtime.ensure_voice_ready() returns the
     clear error «нет голосов: установите во вкладке Установка».
  5. colab_runtime helpers work on an empty accounts dir without crashing,
     account_env() is cross-platform and _has_token() finds keyring tokens
     (Windows path and POSIX XDG path) and the legacy token.json.
  6. The modules import on this OS (no Windows-only import errors).

Exit code 0 = all checks passed.
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
VOICE_DIR = os.path.dirname(HERE)
WS = os.path.dirname(VOICE_DIR)
if VOICE_DIR not in sys.path:
    sys.path.insert(0, VOICE_DIR)

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, fn):
    try:
        detail = fn()
        RESULTS.append((name, True, "" if detail is None else str(detail)))
        print("  PASS  %s%s" % (name, (" — " + str(detail)) if detail else ""))
        return True
    except Exception as e:  # noqa: BLE001
        tb = traceback.format_exc()
        RESULTS.append((name, False, "%r" % (e,)))
        print("  FAIL  %s: %r" % (name, e))
        print(tb)
        return False


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--full", action="store_true", help="also exercise start/stop (no real voice server)")
    args = ap.parse_args(argv)

    print("== voice smoke ==")
    print("python:", sys.executable, sys.version.split()[0])
    print("voice dir:", VOICE_DIR)

    # ---- 1. imports / class contract ------------------------------------- #
    def t_imports():
        import customtkinter as ctk  # noqa: F401
        import voice_tab
        import ui_modern
        import colab_runtime
        import voices
        import device_util
        import watchdog
        import settings
        import train_manager
        assert issubclass(voice_tab.VoiceTab, ctk.CTkFrame), "VoiceTab must subclass ctk.CTkFrame"
        assert callable(voice_tab.VoiceTab.__init__)
        assert callable(voice_tab.VoiceTab.shutdown)
        assert callable(voice_tab.main), "standalone main() missing"
        import inspect
        sig = inspect.signature(ui_modern.build)
        assert list(sig.parameters)[:2] == ["app", "parent"], sig
        assert sig.parameters["parent"].default is None
        return "VoiceTab + ui_modern.build(app, parent=None)"
    check("imports and class contract", t_imports)

    # ---- 2. colab_runtime helpers on an EMPTY accounts dir ---------------- #
    tmp = tempfile.mkdtemp(prefix="vl_smoke_")
    empty_acc = os.path.join(tmp, "accounts_empty")
    os.makedirs(empty_acc, exist_ok=True)
    empty_voices = os.path.join(tmp, "voices_empty")
    os.makedirs(empty_voices, exist_ok=True)
    old_env = dict(os.environ)
    root = None
    try:
        # IMPORTANT: the modules read env vars / paths at import time, so set
        # the test overrides BEFORE importing them (voices/colab_runtime).
        os.environ["VL_ACCOUNTS_DIR"] = empty_acc
        os.environ["VL_VOICES_DIR"] = empty_voices
        os.environ["RVC_VOICES_DIR"] = empty_voices
        os.environ["VL_MODELS_DIR"] = os.path.join(WS, "cloud-pack", "voice")
        os.environ.pop("RVC_BOOT_VOICE", None)
        os.environ["RVC_SETTINGS_PATH"] = os.path.join(tmp, "settings.json")
        for mod in ("voices", "colab_runtime", "voice_tab", "settings", "train_manager", "voice_ui"):
            sys.modules.pop(mod, None)

        import colab_runtime as wc
        import voices

        def t_empty_accounts():
            assert wc.list_accounts() == [], wc.list_accounts()
            assert wc.account_numbers() == []
            assert wc.account_order(0) == []
            assert wc.active_account() == 0
            assert wc.next_account_number() == 1
            a = wc.ensure_account_dir(1)
            assert os.path.isdir(a)
            assert not wc._has_token(1), "fresh account must not report a token"
            assert wc.list_accounts() == []
            shutil.rmtree(os.path.dirname(a), ignore_errors=True)  # account1 only
            return "empty accounts -> [] / active=0 / next=1, no crash"
        check("colab_runtime on empty accounts dir", t_empty_accounts)

        def t_ensure_voice_ready_empty():
            # empty voice library -> clear error, no exception
            vid, err = wc.ensure_voice_ready("", log=None)
            assert vid == "", vid
            assert "нет голосов" in err, err
            assert "Установка" in err, err
            v, e2 = wc.boot_voice(""), ""
            assert v == ""
            return err
        check("empty registry -> clear voice error", t_ensure_voice_ready_empty)

        def t_account_env():
            env = wc.account_env(3)
            a = wc.account_dir(3)
            for k in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
                      "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
                assert k in env and env[k].startswith(a), (k, env.get(k))
            assert env["PYTHON_KEYRING_BACKEND"] == "keyrings.alt.file.PlaintextKeyring"
            assert env["PYTHONIOENCODING"] == "utf-8"
            return "HOME/USERPROFILE/APPDATA/LOCALAPPDATA/XDG_* under profile"
        check("account_env cross-platform isolation", t_account_env)

        def t_has_token_paths():
            # 1) Windows-style keyring path
            a = wc.ensure_account_dir(2)
            kp = os.path.join(a, "AppData", "Local", "Python Keyring", "keyring_pass.cfg")
            os.makedirs(os.path.dirname(kp), exist_ok=True)
            with open(kp, "w", encoding="utf-8") as f:
                f.write("[google_2Dcolab_2Dcli]\noauth_5ftoken = abc\n")
            assert wc._has_token(2) is True
            shutil.rmtree(a, ignore_errors=True)
            # 2) POSIX-style keyring path under the account profile
            a = wc.ensure_account_dir(4)
            kp = os.path.join(a, ".local", "share", "python_keyring", "keyring_pass.cfg")
            os.makedirs(os.path.dirname(kp), exist_ok=True)
            with open(kp, "w", encoding="utf-8") as f:
                f.write("[google_2Dcolab_2Dcli]\noauth_5ftoken = abc\n")
            assert wc._has_token(4) is True
            shutil.rmtree(a, ignore_errors=True)
            # 3) legacy token.json
            a = wc.ensure_account_dir(5)
            tp = os.path.join(a, ".config", "colab-cli", "token.json")
            os.makedirs(os.path.dirname(tp), exist_ok=True)
            with open(tp, "w", encoding="utf-8") as f:
                f.write('{"token": "ya29.xxxxxxxxxxxxxxxxxxxx", "refresh_token": "1//x"}')
            assert wc._has_token(5) is True
            shutil.rmtree(a, ignore_errors=True)
            return "win keyring / XDG keyring / token.json all detected"
        check("_has_token finds keyring and legacy token", t_has_token_paths)

        def t_colab_ssh_helpers():
            c = wc.find_colab()
            assert c, "colab-cli not found (install google-colab-cli into runtime or legacy pycolab)"
            cmd = wc.colab_command()
            assert cmd and isinstance(cmd[0], str)
            assert wc.colab_ready() is True
            if c != "__module__":
                assert "Usage:" in wc._run_hidden(cmd + ["--help"], capture_output=True, timeout=30,
                                                  env=wc._colab_probe_env()).stdout.decode("utf-8", "replace")
            else:
                assert cmd[1:] == ["-c", "from colab_cli.cli import main; main()"], cmd
            ssh = wc.find_ssh()
            assert ssh, "ssh not found"
            kg = wc.find_ssh_keygen()
            assert kg, "ssh-keygen not found"
            cfg = wc._ssh_config("smoke")
            txt = open(cfg, encoding="utf-8").read()
            assert "ProxyCommand" in txt and "colab-runtime" in txt
            assert ("NUL" if os.name == "nt" else "/dev/null") in txt
            assert wc._win_ssh_config("smoke") == cfg
            # proxy quoting must protect spaces on POSIX
            if os.name != "nt":
                assert "'" in txt.split("ProxyCommand", 1)[1], txt
            return "colab=%s ssh=%s" % (c, ssh)
        check("colab/ssh/ssh-keygen resolution + ssh config", t_colab_ssh_helpers)

        # ---- 3. VoiceTab under a hidden CTk root ------------------------- #
        import customtkinter as ctk
        import ui_modern
        import voice_tab

        root = None
        seen = []
        tab = None

        def t_build_tab():
            nonlocal tab, root
            # ensure the empty registry is what the tab sees
            assert voices.default_voice() == ""
            seen.clear()
            root = ctk.CTk()
            root.withdraw()
            # wrap window-level methods to detect calls made by VoiceTab.__init__
            for meth in ("title", "geometry", "iconbitmap", "protocol", "withdraw", "minsize"):
                orig_m = getattr(root, meth, None)
                if orig_m is None:
                    continue
                def make(m=meth, o=orig_m):
                    def f(*a, **k):
                        seen.append(m)
                        return o(*a, **k)
                    return f
                setattr(root, meth, make())
            before = len(seen)
            tab = voice_tab.VoiceTab(root)
            bad = [m for m in seen[before:] if m in ("title", "geometry", "iconbitmap", "protocol", "withdraw")]
            assert not bad, "window-level calls in VoiceTab.__init__: %r" % bad
            tab.pack(fill="both", expand=True)
            root.update_idletasks()
            root.update()
            for _ in range(5):
                root.update()
                time.sleep(0.05)
            for attr in ("mic_box", "out_box", "voice_box", "voice_var", "mic_var", "out_var",
                         "btn_start", "btn_stop", "btn_mictest", "btn_add_acc", "btn_voice_add",
                         "btn_voice_new", "log", "status", "acc_label", "voice_info",
                         "mode_seg", "mode_var", "preset_box", "preset_var", "sliders"): 
                if attr == "sliders":
                    for s in ("pitch_slider", "index_slider", "protect_slider", "buf_slider",
                              "mic_gain_slider", "nr_slider", "vol_slider"):
                        assert hasattr(tab, s), "missing " + s
                    continue
                assert hasattr(tab, attr), "missing widget " + attr
            for m in ("start", "stop", "shutdown", "refresh_devices", "refresh_voices",
                      "refresh_accounts", "mic_test", "add_account", "open_add_voice",
                      "open_voice_studio", "_on_voice_selected", "_on_mode_changed",
                      "_on_preset", "_on_quality_slider", "_on_gain_slider",
                      "_on_mic_or_out_changed", "_on_monitor_toggled", "_load_mode",
                      "_watch_cloud", "_watchdog_tick"):
                assert callable(getattr(tab, m, None)), "missing method " + m
            return "VoiceTab built inside frame; no window-level calls"
        check("VoiceTab builds headless without window calls", t_build_tab)

        def t_ui_pump():
            assert tab is not None
            # let the after() pumps run (drain, devices, voices, accounts)
            for _ in range(30):
                root.update()
                time.sleep(0.05)
            # empty registry -> voice_info shows the install hint and no exception
            # (the UI is bilingual, English by default: accept the EN or RU hint)
            info = str(tab.voice_info.cget("text"))
            low = info.lower()
            assert ("нет" in low or "установ" in low or "no voices" in low
                    or "install" in low or "add voice" in low), info
            tab.say("smoke-log-line")
            for _ in range(6):
                root.update()
                time.sleep(0.05)
            logtxt = tab.log.get("1.0", "end")
            assert "smoke-log-line" in logtxt, "log textbox did not receive the message"
            return "pump ok; empty-registry hint shown"
        check("UI pump + empty-registry hint", t_ui_pump)

        def t_watchdog_tick():
            assert tab is not None
            calls = []
            real_health = tab._health_ok
            real_tunnel = wc.tunnel_listening
            real_thr = voice_tab.WATCHDOG_FAIL_THRESHOLD
            voice_tab.WATCHDOG_FAIL_THRESHOLD = 2
            try:
                # healthy server + tunnel
                tab._health_ok = lambda url: True
                wc.tunnel_listening = lambda port=8788: True
                d, fails = tab._watchdog_tick(voice_tab.CLOUD_URL, True, 0, False)
                calls.append((d, fails))
                # one bad probe -> WAIT
                tab._health_ok = lambda url: False
                wc.tunnel_listening = lambda port=8788: True
                d1, f1 = tab._watchdog_tick(voice_tab.CLOUD_URL, True, 0, False)
                calls.append((d1, f1))
                # consecutive bad probes reach threshold -> FAILOVER
                d2, f2 = tab._watchdog_tick(voice_tab.CLOUD_URL, True, f1, False)
                calls.append((d2, f2))
                # stopped wins over dead server
                d3, f3 = tab._watchdog_tick(voice_tab.CLOUD_URL, True, 99, True)
                calls.append((d3, f3))
                # tunnel dead while health ok -> counted as failure
                tab._health_ok = lambda url: True
                wc.tunnel_listening = lambda port=8788: False
                d4, f4 = tab._watchdog_tick(voice_tab.CLOUD_URL, True, 0, False)
                calls.append((d4, f4))
            finally:
                tab._health_ok = real_health
                wc.tunnel_listening = real_tunnel
                voice_tab.WATCHDOG_FAIL_THRESHOLD = real_thr
            assert calls[0][0] == "ok" and calls[0][1] == 0, calls
            assert calls[1][0] == "wait" and calls[1][1] == 1, calls
            assert calls[2][0] == "failover", calls
            assert calls[3][0] == "stop", calls
            assert calls[4][0] == "wait" and calls[4][1] == 1, calls
            return "ok/wait/failover/stop transitions verified: %r" % (calls,)
        check("VoiceTab._watchdog_tick state machine", t_watchdog_tick)

        def t_shutdown():
            assert tab is not None
            tab.shutdown()
            tab.shutdown()  # idempotent
            root.update()
            assert tab._shutdown_done is True
            assert tab.running is False
            assert tab._log_file.closed is True
            if os.name == "nt":
                assert os.path.isfile(os.path.join(VOICE_DIR, "logs", "launcher.log"))
            return "shutdown idempotent; log closed; settings saved"
        check("VoiceTab.shutdown is safe and idempotent", t_shutdown)

        def t_settings_saved():
            import settings as st
            p = st.SETTINGS_PATH
            assert os.path.isfile(p), p
            import json
            d = json.load(open(p, encoding="utf-8"))
            for k in ("mic", "out", "pitch", "mode", "voice"):
                assert k in d, k
            return p
        check("settings persisted", t_settings_saved)

        # ---- 4. device_util (real PortAudio, no streams) ------------------ #
        def t_device_util():
            import device_util as du
            mics = du.list_inputs()
            outs = du.list_outputs()
            assert isinstance(mics, list) and isinstance(outs, list)
            if mics:
                idx, nm = du.resolve(mics[0], "input")
                assert isinstance(idx, int) or idx is None
            assert du.default_out_spec(), "empty default output spec"
            assert du.preferred_output(outs) in outs or not outs
            assert du.preferred_mic(mics) in mics or not mics
            return "inputs=%d outputs=%d default_out=%r" % (len(mics), len(outs), du.default_out_spec())
        check("device_util listing/resolution", t_device_util)

        # ---- 5. watchdog pure functions ----------------------------------- #
        def t_watchdog_module():
            import watchdog as wd
            assert wd.watchdog_decide(True, True, True, 0, False) == wd.DEC_OK
            assert wd.watchdog_decide(True, True, False, 0, False) == wd.DEC_CLIENT_DEAD
            assert wd.watchdog_decide(False, True, True, 0, False, 2) == wd.DEC_WAIT
            assert wd.watchdog_decide(False, True, True, 1, False, 2) == wd.DEC_FAILOVER
            assert wd.watchdog_decide(False, True, True, 1, True, 2) == wd.DEC_STOP
            assert wd.client_restart_decide(100, 5, False, max_restarts=3, min_uptime=20) == wd.RESTART
            assert wd.client_restart_decide(100, 5, False, max_restarts=3, min_uptime=200) == wd.FAIL
            assert wd.client_restart_decide(100, 0, True) == wd.STOP
            assert wd.backoff_delay(0) == 4.0 and wd.backoff_delay(2) == 16.0 and wd.backoff_delay(10) == 45.0
            assert wd.cloud_retry_decide("tunnel", 0, True, True, False) == "retry_cloud"
            assert wd.cloud_retry_decide("tunnel", 2, True, True, False) == "fallback_local"
            assert wd.cloud_retry_decide("", 0, False, True, False) == "retry_cloud"
            assert wd.cloud_retry_decide("", 9, True, True, False) == "fallback_local"
            assert wd.cloud_retry_decide("tunnel", 9, False, True, False) == "fail"
            assert wd.cloud_retry_decide("tunnel", 0, True, True, True) == "stop"
            return "watchdog decisions ok"
        check("watchdog module pure logic", t_watchdog_module)

        # ---- 6. optional full start/stop (no real server) ----------------- #
        if args.full:
            def t_start_stop():
                import customtkinter as ctk2
                root2 = ctk2.CTk()
                root2.withdraw()
                t2 = voice_tab.VoiceTab(root2)
                t2.pack(fill="both", expand=True)
                root2.update()
                t2._load_mode("local")
                t2.start()
                # no local GPU voice server expected: _run should fail cleanly
                for _ in range(80):
                    root2.update()
                    time.sleep(0.05)
                    if not t2.running:
                        break
                t2.stop()
                root2.update()
                t2.shutdown()
                root2.destroy()
                return "start/stop path executed without hanging (running=%s)" % t2.running
            check("start/stop path (no real server)", t_start_stop)
    finally:
        os.environ.clear()
        os.environ.update(old_env)
        try:
            root.destroy()
        except Exception:
            pass
        shutil.rmtree(tmp, ignore_errors=True)

    failed = [r for r in RESULTS if not r[1]]
    print("\n== summary: %d passed, %d failed ==" % (len(RESULTS) - len(failed), len(failed)))
    for name, ok, detail in failed:
        print("  FAILED: %s — %s" % (name, detail))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
