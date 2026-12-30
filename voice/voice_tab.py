# -*- coding: utf-8 -*-
"""RVC Cloud Voice Changer — Windows launcher (one click, no WSL needed).

Flow:
  1. Try to bring up a free Google Colab T4 runtime using the NATIVE Windows
     colab-cli (rvc-cloud/wincolab.py; python in rvc-cloud/pycolab). No WSL
     process, no vmmem: the tunnel is a plain Windows OpenSSH process.
  2. If Colab T4 capacity is unavailable (HTTP 503) or anything fails, fall back
     to the LOCAL server on this PC's NVIDIA GPU (port 8767).
  3. Start the streaming client: mic -> server (RVC) -> CABLE Input (VB-Audio).

The voice is started ONLY by pressing "▶ Запустить голос" (or with the explicit
--autostart flag). Everything is logged to rvc-cloud/logs/launcher.log as well
as to the window.

In the game / app choose "CABLE Output (VB-Audio Virtual Cable)" as microphone.
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.parse
import urllib.request
from tkinter import messagebox, ttk

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import settings as user_settings  # noqa: E402
import train_manager as tm  # noqa: E402
import ui_modern  # noqa: E402
import voices  # noqa: E402
import wincolab as wc  # noqa: E402

# The voice library module lives next to the launcher, so importing it above
# also validates the deployment; the UI dialogs are imported lazily so that a
# broken dialog never prevents the voice changer from starting.
WS = os.path.dirname(HERE)
LOGS = os.path.join(HERE, "logs")
os.makedirs(LOGS, exist_ok=True)
LAUNCHER_LOG = os.path.join(LOGS, "launcher.log")
CLIENT = os.path.join(HERE, "client_rvc.py")
RUST_CLIENT = os.path.join(HERE, "rvc-client-rs", "target", "release", "rvc-client.exe")
LOCAL_UP = os.path.join(HERE, "local_rvc_up.py")
MIC_CHECK = os.path.join(HERE, "mic_check.py")
ICON_ICO = os.path.join(HERE, "rvc.ico")
PYCOLAB = os.path.join(HERE, "pycolab")
PYCOLAB_PY = os.path.join(PYCOLAB, "Scripts", "python.exe")
WIN_LOGIN = os.path.join(HERE, "tools", "win_login.py")
CLOUD_SESSION = os.environ.get("RVC_COLAB_SESSION", "rvc")
LOCAL_PORT = 8767
CLOUD_PORT = 8788
CLOUD_URL = f"http://127.0.0.1:{CLOUD_PORT}"
LOCAL_URL = f"http://127.0.0.1:{LOCAL_PORT}"
HEALTH_TIMEOUT = 4.0
HEALTH_FAILS_BEFORE_SWITCH = 4   # ~12-16 s of no /health -> fail over
AUTOSWITCH = os.environ.get("RVC_AUTOSWITCH", "1") != "0"

DEFAULT_MIC = "Микрофон (3- USB PnP Audio Device)@MME"
DEFAULT_OUT = "CABLE Input (VB-Audio Virtual Cable)@MME"

# Never flash a console window: every helper process (rvc-client.exe, python
# fallback client, colab-cli, powershell, login helper) is a console program
# and would otherwise open its own black window on the desktop.
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
_HIDDEN_STARTUP = None
if os.name == "nt":
    try:
        _HIDDEN_STARTUP = subprocess.STARTUPINFO()
        _HIDDEN_STARTUP.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        _HIDDEN_STARTUP.wShowWindow = 0  # SW_HIDE
    except Exception:  # noqa: BLE001
        _HIDDEN_STARTUP = None


def _hidden_kwargs() -> dict:
    """subprocess kwargs that create the child without a visible console."""
    kw: dict = {}
    if _NO_WINDOW:
        kw["creationflags"] = _NO_WINDOW
    if _HIDDEN_STARTUP is not None:
        kw["startupinfo"] = _HIDDEN_STARTUP
    return kw


class Launcher(ui_modern.ctk.CTk):
    def __init__(self):
        super().__init__()
        self.q: queue.Queue[str] = queue.Queue()
        self.up_proc: subprocess.Popen | None = None
        self.client_proc: subprocess.Popen | None = None
        self.login_proc: subprocess.Popen | None = None
        self.running = False
        self.mic_testing = False
        self.account_adding = False
        try:
            self.active_account = int(wc.active_account() or 0)
        except Exception:  # noqa: BLE001
            self.active_account = 0
        self.failover_request = threading.Event()
        self.shutdown_request = threading.Event()
        self.restart_client_request = threading.Event()
        self.restart_all_request = threading.Event()
        self._job: dict = {}
        self.voices: list[dict] = []
        self.active_voice = ""
        self.switching_voice = False
        self._failover_pending = False
        self._preferred_account = 0
        self.active_url = ""
        self._last_cloud_error = ""
        self._last_cloud_stage = ""
        self._cloud_attempts = 0
        self.settings = user_settings.load()
        self.control_path = os.path.join(LOGS, "client_control.json")
        self._suppress_live = False
        self._save_timer = None
        self._preset_applying = False
        try:
            voices.migrate_single_voice()
        except Exception:  # noqa: BLE001
            pass
        self._log_file = open(LAUNCHER_LOG, "a", encoding="utf-8", errors="replace")
        self._log_file.write("\n=== launcher start %s (pid %d) args=%s ===\n"
                             % (time.strftime("%Y-%m-%d %H:%M:%S"), os.getpid(), sys.argv[1:]))
        self._log_file.flush()
        self._build()
        self._load_settings_into_ui()
        self.after(120, self._drain)
        self.after(200, self.refresh_devices)
        self.after(300, self.refresh_voices)
        self.after(400, self.refresh_accounts)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---------- logging ----------
    def say(self, msg: str):
        """Thread-safe log: UI queue + launcher.log file."""
        self.q.put(("log", msg))
        try:
            self._log_file.write("%s %s\n" % (time.strftime("%H:%M:%S"), msg))
            self._log_file.flush()
        except Exception:  # noqa: BLE001
            pass

    # ---------- UI ----------
    def _build(self):
        ui_modern.build(self)

    # ---------- settings (persisted + applied live) ----------
    def _load_settings_into_ui(self):
        s = self.settings
        self._suppress_live = True
        try:
            mode_label = {"auto": "Авто", "cloud": "Colab T4", "local": "Локально"}.get(s.get("mode", "auto"), "Авто")
            try:
                self.mode_seg.set(mode_label)
            except Exception:  # noqa: BLE001
                pass
            self.mode_var.set(mode_label)
            self.mic_var.set(s.get("mic") or DEFAULT_MIC)
            self.out_var.set(s.get("out") or DEFAULT_OUT)
            self.sens_var.set(s.get("sensitivity") or "низкая")
            self.monitor_var.set(bool(s.get("monitor")))
            self.pitch_slider.set(float(s.get("pitch", 12.0)))
            self.index_slider.set(float(s.get("index_rate", 1.0)))
            self.protect_slider.set(float(s.get("protect", 0.33)))
            self.buf_slider.set(float(s.get("buffer", 0.8)))
            self.mic_gain_slider.set(float(s.get("mic_gain", 1.0)))
            self.nr_slider.set(float(s.get("nr", 0.6)))
            self.vol_slider.set(float(s.get("out_gain", 0.7)))
        finally:
            self._suppress_live = False
        self._update_quality_labels()
        # do not touch voice here: refresh_voices() runs after this and
        # picks the running server's voice / registry default.

    def _update_quality_labels(self):
        self.pitch_lbl.configure(text="%+.0f" % float(self.pitch_slider.get()))
        self.index_lbl.configure(text="%.2f" % float(self.index_slider.get()))
        self.protect_lbl.configure(text="%.2f" % float(self.protect_slider.get()))
        self.buf_lbl.configure(text="%.2f с" % float(self.buf_slider.get()))
        self.mic_gain_lbl.configure(text="%.2f×" % float(self.mic_gain_slider.get()))
        self.nr_lbl.configure(text="%d%%" % round(float(self.nr_slider.get()) * 100))
        self.vol_lbl.configure(text="%d%%" % round(float(self.vol_slider.get()) * 100))

    def _read_ui_settings(self) -> dict:
        s = dict(self.settings)
        s.update({
            "mode": {"Авто": "auto", "Colab T4": "cloud", "Локально": "local"}.get(
                self.mode_var.get().strip(), "auto"),
            "pitch": round(float(self.pitch_slider.get()), 2),
            "index_rate": round(float(self.index_slider.get()), 3),
            "protect": round(float(self.protect_slider.get()), 3),
            "buffer": round(float(self.buf_slider.get()), 2),
            "mic_gain": round(float(self.mic_gain_slider.get()), 2),
            "nr": round(float(self.nr_slider.get()), 2),
            "out_gain": round(float(self.vol_slider.get()), 2),
            "monitor": bool(self.monitor_var.get()),
            "sensitivity": self.sens_var.get().strip() or "низкая",
            "mic": self.mic_var.get().strip(),
            "out": self.out_var.get().strip(),
            "voice": getattr(self, "active_voice", "") or s.get("voice", ""),
        })
        return user_settings.normalize(s)

    def _schedule_save(self):
        if self._save_timer is not None:
            try:
                self.after_cancel(self._save_timer)
            except Exception:  # noqa: BLE001
                pass
        self._save_timer = self.after(350, self._save_settings_now)

    def _save_settings_now(self):
        self._save_timer = None
        try:
            self.settings = user_settings.save(self._read_ui_settings())
        except Exception as e:  # noqa: BLE001
            self.say("[settings] не удалось сохранить: %r" % (e,))

    def _on_mode_changed(self, label: str):
        self.mode_var.set(label)
        self._save_settings_now()
        if self.running:
            # mode picked while the voice is live: switch the active transport
            self.restart_all_request.set()
            ui_modern.set_status(self, "Переключаю режим…", "run")
        else:
            text = {"Авто": "Авто: Colab T4 → локальная GPU при 503",
                    "Colab T4": "Только Colab T4 (без локального fallback)",
                    "Локально": "Только локальная GPU (без Colab)"}.get(label, "")
            if text:
                ui_modern.set_status(self, text)

    def _on_gain_slider(self, name: str, _value=None):
        if self._suppress_live:
            return
        self._update_quality_labels()
        self._apply_live_settings()

    def _on_quality_slider(self, name: str, _value=None):
        if self._suppress_live:
            return
        self._update_quality_labels()
        # manual edit -> preset becomes "custom"
        cur = self.preset_var.get()
        if cur in user_settings.QUALITY_PRESETS:
            pr = user_settings.QUALITY_PRESETS[cur]
            if (abs(float(self.pitch_slider.get()) - pr["pitch"]) > 0.01 or
                    abs(float(self.index_slider.get()) - pr["index_rate"]) > 0.005 or
                    abs(float(self.protect_slider.get()) - pr["protect"]) > 0.005):
                self._preset_applying = True
                try:
                    self.preset_var.set("Свои настройки")
                finally:
                    self._preset_applying = False
        self._apply_live_settings()

    def _on_preset(self, name: str):
        if self._preset_applying:
            return
        self.preset_var.set(name)
        pr = user_settings.QUALITY_PRESETS.get(name)
        if not pr:
            return
        self._suppress_live = True
        try:
            self.pitch_slider.set(pr["pitch"])
            self.index_slider.set(pr["index_rate"])
            self.protect_slider.set(pr["protect"])
        finally:
            self._suppress_live = False
        self._update_quality_labels()
        self._apply_live_settings()

    def _apply_live_settings(self):
        """Save + push settings to the running server (POST /config) and the
        running Rust client (control file).  Changes that the client only reads
        at startup (microphone / output device / monitor / sensitivity) restart
        the client so every editable control takes effect immediately."""
        self._schedule_save()
        s = self._read_ui_settings()
        self.settings = s
        self._push_client_control(s)
        self._apply_server_config(s)
        if self.running and self._job:
            # device / monitor / sensitivity changes need a new client process
            restart_keys = ("mic", "out", "monitor", "sens")
            changed = False
            for k in restart_keys:
                cur = {"mic": s["mic"], "out": s["out"], "monitor": bool(s["monitor"]),
                       "sens": s["sensitivity"]}[k]
                if self._job.get(k) != cur:
                    changed = True
                    break
            if changed:
                self._job.update({
                    "mic": s["mic"], "out": s["out"], "monitor": bool(s["monitor"]),
                    "sens": s["sensitivity"],
                })
                self.restart_client_request.set()

    def _on_mic_or_out_changed(self, _value=None):
        if self._suppress_live:
            return
        self._apply_live_settings()

    def _on_monitor_toggled(self):
        if self._suppress_live:
            return
        self._apply_live_settings()

    def _push_client_control(self, s: dict | None = None):
        s = s or self._read_ui_settings()
        try:
            payload = user_settings.client_control(s)
            tmp = self.control_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f)
            os.replace(tmp, self.control_path)
        except Exception as e:  # noqa: BLE001
            self.say("[settings] не удалось записать control: %r" % (e,))

    def _running_server(self) -> str:
        """URL of the server currently serving the voice (active one first), or ''."""
        cands = []
        if getattr(self, "active_url", ""):
            cands.append(self.active_url)
        # if a voice client is running, prefer the mode it was started in
        if self._job:
            if self._job.get("mode") == "local":
                cands += [LOCAL_URL, CLOUD_URL]
            else:
                cands += [CLOUD_URL, LOCAL_URL]
        else:
            cands += [CLOUD_URL, LOCAL_URL]
        for url in cands:
            try:
                req = urllib.request.Request(url + "/health", headers={"Connection": "close"})
                with urllib.request.urlopen(req, timeout=2.0) as r:
                    info = json.loads(r.read(4096).decode("utf-8", "replace"))
                if info.get("ready"):
                    return url
            except Exception:
                continue
        return ""

    def _apply_server_config(self, s: dict | None = None, force: bool = False):
        s = s or self._read_ui_settings()
        url = self._running_server()
        if not url:
            return
        key = (url, round(float(s["pitch"]), 2), round(float(s["index_rate"]), 3),
               round(float(s["protect"]), 3))
        if not force and key == getattr(self, "_last_cfg_applied", None):
            return
        try:
            body = json.dumps({"pitch": s["pitch"], "index_rate": s["index_rate"],
                               "protect": s["protect"]}).encode("utf-8")
            req = urllib.request.Request(url + "/config", data=body, method="POST",
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=6) as r:
                r.read()
            self._last_cfg_applied = key
            self.say("[settings] применено на сервере %s: pitch=%+.0f index=%.2f protect=%.2f"
                     % (url, s["pitch"], s["index_rate"], s["protect"]))
        except Exception as e:  # noqa: BLE001
            self.say("[settings] сервер не принял настройки: %r" % (e,))

    # ---------- log / UI queue ----------
    # Worker threads never touch Tk directly: they put messages on this queue,
    # and the main thread drains it in _drain().  say() is defined above and
    # also appends to logs/launcher.log.
    def _drain(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self.log.insert("end", payload + "\n")
                    self.log.see("end")
                elif kind == "status":
                    low = payload.lower()
                    if "работает" in low:
                        ui_modern.set_status(self, payload, "ok")
                    elif "переключ" in low or "запуск" in low or "поднима" in low or "готовлю" in low:
                        ui_modern.set_status(self, payload, "run")
                    elif "не удалось" in low or "ошибк" in low:
                        ui_modern.set_status(self, payload, "warn")
                    else:
                        ui_modern.set_status(self, payload, "info")
                elif kind == "fail":
                    self.running = False
                    self.btn_start.configure(state="normal")
                    self.btn_stop.configure(state="disabled")
                    ui_modern.set_status(self, "Остановлено: " + payload, "bad")
                elif kind == "buttons":
                    self.btn_start.configure(state=payload[0])
                    self.btn_stop.configure(state=payload[1])
                elif kind == "accounts":
                    self.acc_label.configure(text=payload)
                elif kind == "btn_add_acc":
                    self.btn_add_acc.configure(state=payload)
                elif kind == "voice_switched":
                    if payload in getattr(self, "_voice_ids", []):
                        self.active_voice = payload
                        self.voice_box.current(self._voice_ids.index(payload))
                        self.refresh_voices(select=payload)
                        self.settings["voice"] = payload
                        self._schedule_save()
                elif kind == "voice_refresh":
                    # server rejected the switch: snap the combobox back to what the server actually runs
                    cur = self._server_voice()
                    self.refresh_voices(select=(cur or None))
                elif kind == "mic_level":
                    self.mic_level.configure(text=payload)
                elif kind == "mictest_done":
                    self.mic_testing = False
                    self.btn_mictest.configure(state="normal")
                    pk, msg = payload
                    self.mic_level.configure(text="уровень: %.3f" % pk)
                    if pk <= 0.005:
                        ui_modern.set_status(self, "Микрофон молчит — проверь гарнитуру", "warn")
        except queue.Empty:
            pass
        self.after(120, self._drain)

    # ---------- device lists ----------
    def refresh_devices(self):
        """Fill the microphone/output comboboxes from PortAudio (name@MME style)."""
        try:
            import sounddevice as sd
            apis = sd.query_hostapis()
            devs = sd.query_devices()
        except Exception as e:  # noqa: BLE001
            self.say("[devices] не удалось получить список: %r" % (e,))
            return
        mics, outs = [], []
        full_names = [d["name"] for d in devs if "MME" not in apis[d["hostapi"]]["name"]]

        def pretty(nm: str) -> str:
            # MME truncates names to 31 chars; restore the full name for display
            if len(nm) >= 30:
                for f in full_names:
                    if f.startswith(nm) or nm.startswith(f[:30]):
                        return f
            return nm

        for i, d in enumerate(devs):
            api = apis[d["hostapi"]]["name"]
            if "MME" not in api:
                continue
            nm = pretty(d["name"])
            if d["max_input_channels"] > 0:
                mics.append("%s@MME" % nm)
            if d["max_output_channels"] > 0 and ("CABLE Input" in nm or "USB PnP" in nm or "Dubbing" in nm):
                outs.append("%s@MME" % nm)
        self.mic_box.configure(values=mics)
        self.out_box.configure(values=outs)
        # keep current selection if it still exists, otherwise pick a sensible default
        cur = self.mic_var.get().strip()
        if cur not in mics:
            for pref in ("USB PnP", "Dubbing Microphone"):
                hit = next((m for m in mics if pref.lower() in m.lower()), None)
                if hit:
                    self.mic_var.set(hit)
                    break
        cur_out = self.out_var.get().strip()
        if cur_out not in outs:
            hit = next((o for o in outs if "CABLE Input" in o), outs[0] if outs else "")
            if hit:
                self.out_var.set(hit)

    # ---------- voices ----------
    @staticmethod
    def _voice_label(v: dict) -> str:
        bits = []
        if v.get("register"):
            bits.append(v["register"])
        if v.get("epochs"):
            bits.append("%s эп." % v["epochs"])
        if v.get("f0_median"):
            bits.append("%.0f Гц" % float(v["f0_median"]))
        tail = " · " + " / ".join(bits) if bits else ""
        star = "★ " if v.get("default") else ""
        return "%s%s%s" % (star, v.get("name") or v.get("id"), tail)

    def _server_voice(self, url: str | None = None) -> str:
        """Voice id the running server currently serves ('' if unknown)."""
        for u in ([url] if url else [CLOUD_URL, LOCAL_URL]):
            try:
                req = urllib.request.Request(u + "/health", headers={"Connection": "close"})
                with urllib.request.urlopen(req, timeout=1.0) as r:
                    info = json.loads(r.read(4096).decode("utf-8", "replace"))
                if info.get("ready"):
                    return str(info.get("voice") or "")
            except Exception:
                continue
        return ""

    def refresh_voices(self, select: str | None = None):
        """Reload the voice library into the combobox (UI thread).
        Without an explicit `select`, the running server's voice wins (it is
        the source of truth while the voice is live)."""
        try:
            vs = voices.list_voices()
            default_id = voices.default_voice()
        except Exception as e:  # noqa: BLE001
            self.say("[voices] ошибка чтения библиотеки: %r" % (e,))
            return
        self.voices = vs
        self._voice_ids = [v["id"] for v in vs]
        labels = [self._voice_label(v) for v in vs]
        self.voice_box.configure(values=labels)
        want = select
        if not want:
            srv = self._server_voice()
            if srv and srv in self._voice_ids:
                want = srv
            elif self.active_voice in self._voice_ids:
                want = self.active_voice
            else:
                want = default_id
        if want in self._voice_ids:
            self.voice_box.current(self._voice_ids.index(want))
            self.voice_var.set(labels[self._voice_ids.index(want)])
            self.active_voice = want
        elif labels:
            self.voice_box.current(0)
            self.voice_var.set(labels[0])
            self.active_voice = self._voice_ids[0]
        else:
            self.voice_var.set("")
        self._update_voice_info()

    def _update_voice_info(self):
        v = next((x for x in self.voices if x["id"] == self.active_voice), None)
        if not v:
            self.voice_info.configure(text="Голосов пока нет — нажми «Добавить голос» или «Создать голос».")
            return
        base = {"titan_medium": "TITAN Medium", "rvc_v2_official": "RVC v2 official"}.get(v.get("base", ""), v.get("base") or "—")
        src = {"mimicore-trainer": "обучен в Mimicore", "rvc-cloud-trainer": "обучен здесь (Colab)",
               "import": "импортирован"}.get(v.get("source", ""), v.get("source") or "—")
        self.voice_info.configure(
            text="Активный голос: %s  |  база: %s  |  эпох: %s  |  %s  |  источник: %s"
                 % (v.get("name"), base, v.get("epochs") or "?", v.get("register") or "—", src))

    def _on_voice_selected(self, _evt=None):
        try:
            i = self.voice_box.current()
        except Exception:
            i = -1
        ids = getattr(self, "_voice_ids", [])
        if i < 0 or i >= len(ids):
            return
        vid = ids[i]
        if vid == self.active_voice:
            return
        self.active_voice = vid
        if self._job:
            self._job["voice"] = vid  # used by bring-up/failover from now on
        self._update_voice_info()
        self.say("[voices] выбран голос: %s" % vid)
        threading.Thread(target=self._switch_voice_worker, args=(vid,), daemon=True).start()

    def _switch_voice_worker(self, vid: str):
        if self.switching_voice:
            return
        self.switching_voice = True
        try:
            url = self._running_server()
            if not url:
                self.say("[voices] сервер не запущен — голос «%s» станет активным при следующем запуске." % vid)
                self.q.put(("status", "Голос выбран: %s" % vid))
                return
            self.q.put(("status", "Переключаю голос…"))
            acc = self.active_account or self._read_active_account()
            ok = tm.sync_and_switch_voice(vid, url, acc, log=lambda m: self.say("[voices] " + m))
            if ok:
                self.say("[voices] сервер переключён на «%s»" % vid)
                self.q.put(("status", "Голос: %s" % vid))
                self._last_cfg_applied = None
                self.q.put(("voice_switched", vid))
            else:
                self.say("[voices] не удалось переключить голос на сервере")
                self.q.put(("status", "Не удалось переключить голос"))
                self.q.put(("voice_refresh", None))
        except Exception as e:  # noqa: BLE001
            self.say("[voices] ошибка переключения: %r" % (e,))
            self.q.put(("voice_refresh", None))
        finally:
            self.switching_voice = False

    def open_add_voice(self):
        try:
            import voice_ui
            voice_ui.AddVoiceDialog(self)
        except Exception as e:  # noqa: BLE001
            self.say("[voices] не удалось открыть окно добавления: %r" % (e,))

    def open_voice_studio(self):
        try:
            import voice_ui
            voice_ui.VoiceStudio(self)
        except Exception as e:  # noqa: BLE001
            self.say("[voices] не удалось открыть студию обучения: %r" % (e,))

    # ---------- mic check ----------
    def mic_test(self):
        """Record 5 s from the selected microphone and show the level live."""
        if self.mic_testing:
            return
        self.mic_testing = True
        self.btn_mictest.configure(state="disabled")
        spec = self.mic_var.get().strip()
        threading.Thread(target=self._mic_test_worker, args=(spec,), daemon=True).start()

    def _mic_test_worker(self, spec: str):
        time.sleep(0.1)
        import sounddevice as sd

        def resolve(s):
            apis = sd.query_hostapis()
            devs = sd.query_devices()
            if s.isdigit():
                return int(s), devs[int(s)]["name"]
            api_want = None
            name = s
            if "@" in s:
                name, api_want = s.rsplit("@", 1)
                name = name.strip(); api_want = api_want.strip().upper()
            key = name.strip().lower().replace(" ", "")
            cands = []
            for i, d in enumerate(devs):
                if d["max_input_channels"] <= 0:
                    continue
                api = apis[d["hostapi"]]["name"].upper()
                dn = d["name"].lower().replace(" ", "")
                if key in dn or dn[:24] in key:
                    cands.append((i, api, d["name"]))
            if not cands:
                return None, None
            if api_want:
                exact = [c for c in cands if api_want == c[1][:len(api_want)]]
                if exact:
                    cands = exact
            cands.sort(key=lambda c: 0 if "MME" in c[1] else 1)
            return cands[0][0], cands[0][2]

        try:
            idx, name = resolve(spec)
            if idx is None:
                self.say("[mic] устройство не найдено: %r (нажми «Проверить микрофон» после выбора)" % spec)
                self.q.put(("mictest_done", (0.0, "не найдено")))
                return
            info = sd.query_devices(idx)
            sr = int(info["default_samplerate"])
            peak = [0.0]
            levels = []

            def cb(indata, frames, t, status):
                # numpy is imported lazily inside sounddevice's callback context
                import numpy as _np
                y = indata[:, 0].astype(_np.float32) / 32768.0
                p = float(_np.abs(y).max()) if y.size else 0.0
                if p > peak[0]:
                    peak[0] = p
                levels.append(p)

            self.say("[mic] слушаю 5 с: %s — скажи что-нибудь…" % name)
            st = sd.InputStream(device=idx, samplerate=sr, channels=1, dtype="int16",
                                blocksize=max(256, int(sr * 0.05)), callback=cb)
            st.start()
            t0 = time.time()
            while time.time() - t0 < 5.0:
                time.sleep(0.15)
                cur = levels[-3:] if levels else [0.0]
                lvl = max(cur)
                bar = "█" * int(min(20, lvl * 20))
                self.q.put(("mic_level", "%s %.3f" % (bar or "·", lvl)))
            st.stop(); st.close()
            p = peak[0]
            if p > 0.05:
                msg = "OK: микрофон слышит (пик %.2f)" % p
            elif p > 0.005:
                msg = "ТИХО: пик %.3f — проверь громкость/усиление микрофона" % p
            else:
                msg = "ТИШИНА: микрофон не даёт звука (пик %.3f). Проверь кнопку mute на гарнитуре, " \
                      "Windows → Конфиденциальность → Микрофон, и переподключи USB." % p
            self.say("[mic] " + msg)
            self.q.put(("mictest_done", (p, msg)))
        except Exception as e:  # noqa: BLE001
            self.say("[mic] ошибка: %r" % (e,))
            self.q.put(("mictest_done", (0.0, "ошибка")))

    # ---------- runner ----------
    def start(self):
        if self.running:
            return
        self.running = True
        self.shutdown_request.clear()
        self.failover_request.clear()
        self.restart_client_request.clear()
        self.restart_all_request.clear()
        self._failover_pending = False
        # read Tk variables on the UI thread; worker threads must not touch Tk
        self.settings = user_settings.save(self._read_ui_settings())
        s = self.settings
        self._job = {
            "mode": s["mode"],
            "prefer_local": s["mode"] == "local",
            "cloud_only": s["mode"] == "cloud",
            "monitor": bool(s["monitor"]),
            "sens": s["sensitivity"],
            "vol": "%d%%" % round(s["out_gain"] * 100),
            "out_gain": s["out_gain"],
            "mic_gain": s["mic_gain"],
            "mic": s["mic"] or DEFAULT_MIC,
            "out": s["out"] or DEFAULT_OUT,
            "buf": "%.2f" % s["buffer"],
            "pitch": s["pitch"],
            "index_rate": s["index_rate"],
            "protect": s["protect"],
            "nr": s["nr"],
            "voice": getattr(self, "active_voice", "") or voices.default_voice(),
        }
        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        ui_modern.set_status(self, "Запускаю…", "run")
        self.log.delete("1.0", "end")
        threading.Thread(target=self._run, daemon=True).start()

    def _pump(self, proc: subprocess.Popen, tag: str):
        assert proc.stdout is not None
        for raw in iter(proc.stdout.readline, b""):
            try:
                line = raw.decode("utf-8", "replace").rstrip()
            except Exception:
                line = str(raw)
            if line:
                self.say(f"{tag} {line}")

    def _ensure_server_voice(self, url: str, voice_id: str, on_cloud: bool):
        """After bring-up: make sure the server serves voice_id (sync + POST /voice)."""
        try:
            info = None
            try:
                with urllib.request.urlopen(url + "/health", timeout=4) as r:
                    info = json.loads(r.read(4096).decode("utf-8", "replace"))
            except Exception:
                pass
            cur = (info or {}).get("voice") or ""
            if cur == voice_id:
                self.say("[voices] сервер уже на голосе: %s" % voice_id)
                return
            self.say("[voices] переключаю сервер с «%s» на «%s»…" % (cur or "?", voice_id))
            acc = self.active_account or self._read_active_account()
            if tm.sync_and_switch_voice(voice_id, url, acc, log=lambda m: self.say("[voices] " + m)):
                self.q.put(("status", "Голос: %s" % voice_id))
            else:
                self.say("[voices] не удалось переключить на «%s» — сервер остаётся на «%s»" % (voice_id, cur or "?"))
        except Exception as e:  # noqa: BLE001
            self.say("[voices] ошибка проверки голоса: %r" % (e,))

    def _cloud_up(self) -> bool:
        """Native Colab bring-up: T4 -> tunnel -> server (no WSL, no vmmem)."""
        self.say("=== 1/3  Поднимаю Colab T4 (перебор аккаунтов) и туннель (1–3 мин) ===")
        voice = self._job.get("voice") or ""
        exclude = self.active_account if self._failover_pending else 0
        hint = self._preferred_account or (0 if exclude else (self.active_account or self._read_active_account()))
        res = wc.bringup(hint, voice, log=self.say, exclude=exclude, parallel=True, should_stop=lambda: self.shutdown_request.is_set() or not self.running)
        if res.get("ok"):
            self.active_account = int(res.get("account") or 0)
            self._failover_pending = False
            self._preferred_account = 0
            self.active_url = res.get("url") or CLOUD_URL
            self.say("[cloud] готово: аккаунт %s, голос %s" % (self.active_account, res.get("voice")))
            return True
        err = (res.get("error") or "не удалось поднять Colab T4").strip()
        stage = (res.get("stage") or "").strip()
        self._last_cloud_error = err
        self._last_cloud_stage = stage
        self.say("[cloud] " + err)
        # A stage error means the T4 itself is fine; the failure was transport
        # (upload/bootstrap/health).  Keep the message honest: do not claim 503.
        if stage and stage not in ("t4",):
            self.say("[cloud] этап: %s (T4 жива; проблема не в доступности GPU)" % stage)
        return False

    def _read_active_account(self) -> int:
        try:
            return int(wc.active_account() or 0)
        except Exception:  # noqa: BLE001
            return 0

    def refresh_accounts(self):
        """Show the signed-in Colab accounts in the UI (background thread)."""
        def work():
            try:
                accts = wc.list_accounts()
            except Exception as e:  # noqa: BLE001
                self.say(f"[accounts] не удалось получить список: {e!r}")
                accts = []
            names, ok = [], 0
            lines = []
            for a in accts:
                n = a.get("n")
                email = a.get("email") or ("аккаунт %s" % n)
                if a.get("ok"):
                    ok += 1
                    names.append(email)
                    lines.append(f"{n}. {email}")
                else:
                    lines.append(f"{n}. {email} — не авторизован")
            if not accts:
                text = "не найдены (нажми «Добавить Google-аккаунт»)"
            elif ok == 0:
                text = "нет авторизованных аккаунтов"
            else:
                # One account per line so nothing is clipped by wrapping and the
                # user can count the accounts at a glance.
                text = f"Подключено {ok} из {len(accts)}:\n" + "\n".join(lines)
                self.say("[accounts] подключено %d: %s" % (ok, "; ".join(names)))
            self.q.put(("accounts", text))

        threading.Thread(target=work, daemon=True).start()

    def _health_ok(self, url: str) -> bool:
        try:
            req = urllib.request.Request(url + "/health", headers={"Connection": "close"})
            with urllib.request.urlopen(req, timeout=HEALTH_TIMEOUT) as r:
                return b'"ready": true' in r.read(4096)
        except Exception:  # noqa: BLE001
            return False

    def _watch_cloud(self, url: str, client: subprocess.Popen):
        """Watch the cloud server; on persistent failure ask _run to fail over."""
        fails = 0
        while self.running and not self.shutdown_request.is_set():
            time.sleep(3.0)
            if not self.running or self.shutdown_request.is_set():
                return
            if client.poll() is not None:
                return
            if self._health_ok(url):
                fails = 0
                continue
            fails += 1
            self.say(f"[watch] Colab не отвечает ({fails}/{HEALTH_FAILS_BEFORE_SWITCH})…")
            if fails >= HEALTH_FAILS_BEFORE_SWITCH:
                self.say("[watch] Colab-сервер перестал отвечать — переключаюсь на другой аккаунт")
                self.failover_request.set()
                return

    def add_account(self):
        """Open a browser OAuth flow to sign in one more Google account (native Windows)."""
        if self.account_adding:
            return
        self.account_adding = True
        self.btn_add_acc.configure(state="disabled")
        self.q.put(("status", "Добавляю Google-аккаунт…"))
        threading.Thread(target=self._add_account_worker, daemon=True).start()

    def _add_account_worker(self):
        proc = None
        try:
            if not os.path.isfile(PYCOLAB_PY):
                self.say("[login] не найден встроенный colab-cli: %s" % PYCOLAB_PY)
                self.q.put(("status", "colab-cli не установлен"))
                return
            n = wc.next_account_number()
            port = 18765 + int(n)  # one loopback port per account slot
            self.say(f"=== Добавляю Colab-аккаунт №{n}: открою браузер с входом Google ===")
            proc = subprocess.Popen(
                [PYCOLAB_PY, "-u", WIN_LOGIN, "--account", str(n), "--port", str(port), "--wait", "600"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0,
                env=dict(os.environ, PYTHONIOENCODING="utf-8"), **_hidden_kwargs())
            self.login_proc = proc
            import webbrowser
            url = None
            opened = False
            for raw in iter(proc.stdout.readline, b""):
                line = raw.decode("utf-8", "replace").rstrip()
                if not line:
                    continue
                if line.startswith("AUTH_URL: "):
                    url = line[len("AUTH_URL: "):].strip()
                    self.say(f"[login] ссылка для входа: {url}")
                    if not opened:
                        opened = True
                        try:
                            webbrowser.open(url)
                            self.say("[login] открыл браузер. Выбери Google-аккаунт, разреши доступ — вкладка сама закроется.")
                        except Exception as e:  # noqa: BLE001
                            self.say(f"[login] не смог открыть браузер: {e!r} — открой ссылку вручную")
                    continue
                self.say(f"[login] {line}")
                if line.startswith("LOGIN_OK:"):
                    email = line.split(":", 1)[1].strip()
                    self.say(f"[login] аккаунт добавлен: {email}")
            rc = proc.wait()
            if rc == 0:
                self.say("[login] готово — теперь при запуске аккаунты будут перебираться автоматически")
                self.q.put(("status", "Аккаунт добавлен"))
            else:
                self.say(f"[login] вход не завершён (код {rc}). Можно повторить.")
                self.q.put(("status", "Вход не завершён"))
        except Exception as e:  # noqa: BLE001
            self.say(f"[login] ошибка: {e!r}")
        finally:
            self.account_adding = False
            self.login_proc = None
            self.q.put(("btn_add_acc", "normal"))
            self.refresh_accounts()

    def _local_up(self) -> bool:
        self.say("=== Локальный сервер на GPU этого ПК ===")
        env = dict(os.environ)
        voice = self._job.get("voice") or ""
        if voice:
            env["RVC_VOICE"] = voice
            self.say("[local] голос: %s" % voice)
        up = subprocess.Popen(
            [sys.executable, "-u", LOCAL_UP],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0, env=env,
            **(_hidden_kwargs()))
        self.up_proc = up
        self._pump(up, "[local]")
        rc = up.wait()
        return rc == 0

    def _start_client(self, url: str) -> subprocess.Popen:
        self.say("=== Запускаю потоковый клиент (микрофон → сервер → кабель) ===")
        self.say(f"URL: {url}")
        sens = {"низкая": "low", "средняя": "medium", "высокая": "high"}.get(
            self._job.get("sens", "низкая"), "low")
        self.say(f"Чувствительность микрофона: {self._job.get('sens', 'низкая')} ({sens})")
        vol_f = float(self._job.get("out_gain", 0.7))
        self.say(f"Громкость голоса (в кабель): {int(round(vol_f * 100))}%")
        # live control file: client polls it and applies gain/gate/buffer on the fly
        self._push_client_control(user_settings.normalize(self._job | {"mode": "auto"}))
        if os.path.isfile(RUST_CLIENT):
            # Lightweight Rust client: ~10 MB RAM vs ~100 MB for the Python one.
            env = dict(os.environ)
            env.update({
                "RVC_URL": url,
                "RVC_IN_DEV": self._job["mic"],
                "RVC_OUT_DEV": self._job["out"],
                "RVC_TARGET_BUFFER": self._job["buf"],
                "RVC_INPUT_PROFILE": sens,
                "RVC_GAIN": str(vol_f),
                "RVC_VERBOSE": "1",
                "RVC_MONITOR_THRU": "1" if self._job.get("monitor") else "0",
                "RVC_CONTROL_FILE": self.control_path,
            })
            self.say("Клиент: rvc-client.exe (Rust, ~10 МБ ОЗУ)")
            proc = subprocess.Popen(
                [RUST_CLIENT], env=env,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0,
                **(_hidden_kwargs()))
        else:
            client_cmd = [sys.executable, "-u", CLIENT,
                          "--url", url,
                          "--in-dev", self._job["mic"],
                          "--out-dev", self._job["out"],
                          "--target-buffer", self._job["buf"],
                          "--verbose"]
            if self._job.get("monitor"):
                client_cmd.append("--monitor-thru")
            client_cmd += ["--input-profile", sens, "--gain", str(vol_f)]
            self.say("Клиент: client_rvc.py (Python fallback)")
            proc = subprocess.Popen(
                client_cmd,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0,
                **(_hidden_kwargs()))
        self.client_proc = proc
        return proc

    def _kill_client(self):
        proc = self.client_proc
        self.client_proc = None
        if proc is not None:
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
        subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'client_rvc|rvc-client-rs|rvc-client\\.exe' } | "
             "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"],
            capture_output=True, **(_hidden_kwargs()))

    def _wait_client(self, client: subprocess.Popen, watch_cloud: bool):
        """Pump client output while watching the Colab server for failures."""
        import threading as _th
        if watch_cloud and AUTOSWITCH:
            _th.Thread(target=self._watch_cloud, args=(CLOUD_URL, client), daemon=True).start()

        def pump():
            self._pump(client, "[voice]")

        pump_thread = _th.Thread(target=pump, daemon=True)
        pump_thread.start()
        while self.running and not self.shutdown_request.is_set():
            if client.poll() is not None:
                break
            if self.restart_client_request.is_set():
                self.say("[settings] перезапускаю клиент (устройства / монитор / чувствительность)…")
                self._kill_client()
                break
            if self.restart_all_request.is_set():
                self.say("[mode] переключаю режим — перезапускаю клиент…")
                self._kill_client()
                break
            if self.failover_request.is_set():
                self.say("[watch] перезапускаю клиент на другом сервере…")
                self._kill_client()
                break
            time.sleep(0.2)
        try:
            client.wait(timeout=5)
        except Exception:  # noqa: BLE001
            pass
        pump_thread.join(timeout=2)

    def _run(self):
        try:
            mode = self._job.get("mode") or ("local" if self._job.get("prefer_local") else "auto")
            cloud_only = bool(self._job.get("cloud_only")) or mode == "cloud"
            use_local = mode == "local" or bool(self._job.get("prefer_local"))
            failover_rounds = 0
            last_failover_ts = 0.0
            while self.running and not self.shutdown_request.is_set():
                self.failover_request.clear()
                restart_all = self.restart_all_request.is_set()
                self.restart_all_request.clear()
                self.restart_client_request.clear()
                if restart_all:
                    # mode changed while live: re-read the chosen transport
                    s = user_settings.load()
                    self.settings = s
                    mode = s["mode"]
                    cloud_only = mode == "cloud"
                    use_local = mode == "local"
                    self._job["mode"] = mode
                    self._job["prefer_local"] = use_local
                    self._job["cloud_only"] = cloud_only
                    failover_rounds = 0
                    self._preferred_account = 0
                    self._failover_pending = False
                    try:
                        wc.kill_tunnel(CLOUD_PORT)
                    except Exception:  # noqa: BLE001
                        pass
                url = None
                on_cloud = False
                if use_local:
                    ui_modern.set_status(self, "Поднимаю локальный сервер на GPU…", "run")
                    if self._local_up():
                        url = LOCAL_URL
                        self.active_url = LOCAL_URL
                else:
                    if not self.active_account:
                        self.active_account = self._read_active_account()
                    self._last_cloud_error = ""
                    self._last_cloud_stage = ""
                    if self._cloud_up():
                        url = self.active_url or CLOUD_URL
                        on_cloud = True
                        ui_modern.set_status(
                            self, f"Голос работает (Colab, аккаунт {self.active_account or '?'})", "ok")
                    else:
                        err = self._last_cloud_error or "не удалось поднять Colab T4"
                        stage = self._last_cloud_stage or ""
                        # Only a REAL "no T4" (503) is a capacity problem.  If the
                        # T4 was obtained but upload/bootstrap failed, retry the
                        # SAME T4 first instead of wrongly falling back to local.
                        transport_fail = bool(stage) and stage not in ("t4",)
                        if transport_fail and self._cloud_attempts < 2 and not self.shutdown_request.is_set():
                            self._cloud_attempts += 1
                            self.say("=== Colab: T4 есть, но сервер не поднялся (%s) — повтор %d/2 ==="
                                     % (stage, self._cloud_attempts))
                            ui_modern.set_status(
                                self, "Colab T4 получена, поднимаю сервер (повтор)…", "run")
                            time.sleep(4)
                            continue
                        self._cloud_attempts = 0
                        self.say("[cloud] Colab не поднялась: " + err)
                        if cloud_only:
                            self._fail(err + ". Переключи режим на «Авто» или «Локально».")
                            return
                        self.say("=== Переключаюсь на локальную GPU ===")
                        if self._local_up():
                            url = LOCAL_URL
                            use_local = True
                if not url:
                    self.say("[!] Не удалось поднять ни Colab, ни локальный сервер.")
                    self._fail("Сервер не запустился")
                    return
                self.say(f"Сервер: {url}")
                self._cloud_attempts = 0
                # Make sure the server serves the voice selected in the UI.
                want_voice = self._job.get("voice") or ""
                if want_voice:
                    self._ensure_server_voice(url, want_voice, on_cloud)
                # push live quality settings to the server and gain/gate to the client
                self._last_cfg_applied = None
                self._apply_server_config(user_settings.normalize(self._job | {"mode": "auto"}), force=True)
                if not on_cloud:
                    ui_modern.set_status(self, "Голос работает (локальная GPU)", "ok")
                client = self._start_client(url)
                self._wait_client(client, watch_cloud=on_cloud)
                if self.shutdown_request.is_set() or not self.running:
                    return
                if self.restart_client_request.is_set():
                    self.restart_client_request.clear()
                    self.say("[settings] клиент перезапущен с новыми настройками")
                    continue
                if self.restart_all_request.is_set():
                    self.say("[mode] переключаю режим…")
                    continue
                if self.failover_request.is_set():
                    # The Colab runtime or tunnel died. Drop the dead tunnel and
                    # try the next account; the old one is put on a cooldown.
                    now = time.time()
                    if now - last_failover_ts > 900:
                        failover_rounds = 0  # a long healthy run resets the counter
                    last_failover_ts = now
                    failover_rounds += 1
                    if failover_rounds > 3:
                        if cloud_only:
                            self._fail("Colab-сессия нестабильна. Переключи режим на «Авто» или «Локально».")
                            return
                        self.say("[watch] слишком много переключений — перехожу на локальную GPU")
                        use_local = True
                        continue
                    self.say(f"[watch] Colab упал — переключаюсь на другой аккаунт (попытка {failover_rounds}/3)")
                    try:
                        if self.active_account:
                            wc.mark_failed(self.active_account, 300)
                        wc.kill_tunnel(CLOUD_PORT)
                    except Exception as exc:  # noqa: BLE001
                        self.say("[watch] не удалось закрыть старый туннель: %r" % (exc,))
                    self._failover_pending = True
                    continue
                if self.running:
                    self.say("[!] Клиент завершился.")
                    self._fail("Клиент остановился")
                return
        except Exception as e:  # noqa: BLE001
            self.say(f"[!] Ошибка: {e!r}")
            self._fail(str(e))

    def _fail(self, msg: str):
        self.running = False
        self.q.put(("fail", msg))

    def stop(self):
        self.running = False
        self.shutdown_request.set()
        self.failover_request.set()
        ui_modern.set_status(self, "Останавливаю…", "warn")
        for p in (self.client_proc, self.up_proc, self.login_proc):
            if p is not None:
                try:
                    p.kill()
                except Exception:
                    pass
        self.client_proc = None
        self.up_proc = None
        self.login_proc = None
        self._kill_client()
        self.btn_start.configure(state="normal")
        self.btn_stop.configure(state="disabled")
        self.btn_add_acc.configure(state="normal")
        self.account_adding = False
        ui_modern.set_status(self, "Остановлено", "info")

    def _load_mode(self, mode: str):
        """Set the connection mode from CLI flags (persisted too)."""
        label = {"auto": "Авто", "cloud": "Colab T4", "local": "Локально"}.get(mode, "Авто")
        try:
            self.mode_seg.set(label)
        except Exception:  # noqa: BLE001
            pass
        self.mode_var.set(label)
        self.settings["mode"] = mode
        self._schedule_save()

    def _on_close(self):
        try:
            if self._save_timer is not None:
                try:
                    self.after_cancel(self._save_timer)
                except Exception:  # noqa: BLE001
                    pass
            self._save_settings_now()
            self.stop()
        finally:
            try:
                self._log_file.close()
            except Exception:
                pass
            self.destroy()


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="RVC Voice Changer launcher")
    ap.add_argument("--autostart", action="store_true", help="start the voice immediately on launch")
    ap.add_argument("--local", action="store_true", help="use the local GPU server (skip Colab)")
    ap.add_argument("--cloud", action="store_true", help="use Colab T4 only (no local fallback)")
    ap.add_argument("--monitor", action="store_true", help="also play the converted voice to the default output (hear yourself)")
    args = ap.parse_args()

    app = Launcher()
    if args.local:
        app._load_mode("local")
    if args.cloud:
        app._load_mode("cloud")
    if args.monitor:
        app.monitor_var.set(True)
        app._apply_live_settings()
    if args.autostart:
        app.after(800, app.start)
    app.mainloop()
