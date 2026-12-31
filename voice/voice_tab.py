# -*- coding: utf-8 -*-
"""VirtualLive — вкладка «Голос» (RVC v2: Colab T4 или локальная GPU).

Встраиваемая вкладка ``VoiceTab(ctk.CTkFrame)``: оболочка VirtualLive
(vl/shell.py) создаёт её внутри своего окна и вызывает ``shutdown()`` при
закрытии.  Файл также запускается как отдельное приложение:

    python voice/voice_tab.py [--autostart] [--local] [--cloud] [--monitor]

Поток работы:
  1. Поднять Colab T4 через colab-cli (colab_runtime.py) и SSH-туннель; при
     503/недоступности T4 в режиме «Авто» — локальный сервер на GPU этого ПК.
  2. Watchdog следит за /health каждые ~15 с и за процессом клиента: если T4
     «умерла» от простоя или сервер/туннель пропали (не по кнопке «Стоп»),
     вкладка сама ищет новую T4 (перебор аккаунтов), перезаливает скрипты/
     модели/голос и перезапускает клиент — без участия пользователя.
  3. Потоковый клиент: микрофон → сервер (RVC) → виртуальный кабель
     (Windows: CABLE Input, macOS: BlackHole 2ch, Linux: VirtualLive_Cable).

Голос НЕ запускается сам: только по кнопке «▶ Запустить голос» или с явным
--autostart.  Лог пишется в voice/logs/launcher.log и в окно.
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

import customtkinter as ctk

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import device_util  # noqa: E402
import settings as user_settings  # noqa: E402
import train_manager as tm  # noqa: E402
import ui_modern  # noqa: E402
import voices  # noqa: E402
import watchdog  # noqa: E402
import colab_runtime as wc  # noqa: E402

WS = os.path.dirname(HERE)
LOGS = os.path.join(HERE, "logs")
os.makedirs(LOGS, exist_ok=True)
LAUNCHER_LOG = os.path.join(LOGS, "launcher.log")
CLIENT = os.path.join(HERE, "client_rvc.py")
RUST_CLIENT = os.path.join(HERE, "rvc-client-rs", "target", "release",
                           "rvc-client.exe" if os.name == "nt" else "rvc-client")
LOCAL_UP = os.path.join(HERE, "local_rvc_up.py")
MIC_CHECK = os.path.join(HERE, "mic_check.py")
ICON_ICO = os.path.join(HERE, "rvc.ico")
PYCOLAB = os.path.join(HERE, "pycolab")
PYCOLAB_PY = (os.path.join(PYCOLAB, "Scripts", "python.exe") if os.name == "nt"
              else os.path.join(PYCOLAB, "bin", "python3"))
LOGIN_HELPER = os.path.join(HERE, "tools", "login_helper.py")
CLOUD_SESSION = os.environ.get("RVC_COLAB_SESSION", "rvc")
LOCAL_PORT = 8767
CLOUD_PORT = 8788
CLOUD_URL = f"http://127.0.0.1:{CLOUD_PORT}"
LOCAL_URL = f"http://127.0.0.1:{LOCAL_PORT}"
HEALTH_TIMEOUT = 4.0
HEALTH_FAILS_BEFORE_SWITCH = 4   # ~12-16 s of no /health -> fail over
AUTOSWITCH = os.environ.get("RVC_AUTOSWITCH", "1") != "0"
# Watchdog: probe /health every WATCHDOG_INTERVAL seconds; FAIL_THRESHOLD
# consecutive dead probes (server or tunnel) mean the T4 is gone.  Colab
# runtimes die from inactivity (~10–30 min) or network drops, so recovery is
# automatic: kill the tunnel, mark the account, bring up a NEW T4 (accounts are
# tried in wc.account_order), re-push scripts and voice, restart the client.
WATCHDOG_INTERVAL = float(os.environ.get("RVC_WATCHDOG_INTERVAL", "15"))
WATCHDOG_FAIL_THRESHOLD = int(os.environ.get("RVC_WATCHDOG_FAILS", "3"))
# Hard cap on automatic cloud re-bring-ups per continuous run before switching
# to the local GPU (auto mode) / stopping (cloud-only), so a permanent outage
# cannot spin forever.
CLOUD_MAX_ROUNDS = int(os.environ.get("RVC_CLOUD_MAX_ROUNDS", "4"))
CLIENT_MAX_RESTARTS = int(os.environ.get("RVC_CLIENT_MAX_RESTARTS", "8"))
MIN_CLIENT_UPTIME = float(os.environ.get("RVC_CLIENT_MIN_UPTIME", "20"))

DEFAULT_MIC = device_util.default_mic_spec()
DEFAULT_OUT = device_util.default_out_spec()


def _hidden_kwargs() -> dict:
    """subprocess kwargs that create the child without a visible console (Windows)."""
    kw: dict = {}
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if flags:
            kw["creationflags"] = flags
        try:
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0  # SW_HIDE
            kw["startupinfo"] = si
        except Exception:  # noqa: BLE001
            pass
    return kw


def _http_json(url: str, timeout: float = 4.0) -> dict | None:
    try:
        req = urllib.request.Request(url, headers={"Connection": "close"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read(4096).decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return None


class VoiceTab(ctk.CTkFrame):
    """Вкладка «Голос»: RVC v2 (Colab T4 / локальная GPU) + потоковый клиент.

    Контракт встраиваемой вкладки (docs/DEV_SPEC.md):
      * ``__init__(self, master)`` — строит UI внутри ``master``; НЕ вызывает
        title/geometry/iconbitmap/protocol/withdraw;
      * ``shutdown()`` — остановить голос/клиент/туннель, сохранить настройки,
        закрыть лог (вызывается оболочкой при закрытии окна).
    """

    def __init__(self, master):
        super().__init__(master, fg_color=ui_modern.BG, corner_radius=0)
        self.q: queue.Queue[str] = queue.Queue()
        self.up_proc: subprocess.Popen | None = None
        self.client_proc: subprocess.Popen | None = None
        self.login_proc: subprocess.Popen | None = None
        self.running = False
        self.mic_testing = False
        self.account_adding = False
        self._shutdown_done = False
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
        # watchdog state
        self._watchdog_fails = 0
        self._watch_gen = 0
        self._cloud_rounds = 0
        self._last_health_ok = time.time()
        try:
            voices.migrate_single_voice()
        except Exception:  # noqa: BLE001
            pass
        self._log_file = open(LAUNCHER_LOG, "a", encoding="utf-8", errors="replace")
        self._log_file.write("\n=== voice tab start %s (pid %d) args=%s ===\n"
                             % (time.strftime("%Y-%m-%d %H:%M:%S"), os.getpid(), sys.argv[1:]))
        self._log_file.flush()
        self._build()
        self._load_settings_into_ui()
        self.after(120, self._drain)
        self.after(200, self.refresh_devices)
        self.after(300, self.refresh_voices)
        self.after(400, self.refresh_accounts)
        # No window-level protocol here: the shell owns WM_DELETE_WINDOW.
        # Standalone main() wires it up itself (see bottom of this file).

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
        ui_modern.build(self, parent=self)

    def _effective_devices(self) -> tuple[str, str]:
        """Mic/out specs for the client: the UI selection, else the OS defaults.

        On Windows the UI list is MME ("name@MME"); on macOS/Linux it is a plain
        device name.  An empty selection falls back to the OS default input and
        the platform virtual cable (CABLE Input / BlackHole 2ch / VirtualLive_Cable).
        """
        s = self._read_ui_settings()
        mic = (s.get("mic") or "").strip() or device_util.default_mic_spec()
        if not mic:
            try:
                mics = device_util.list_inputs()
                mic = mics[0] if mics else ""
            except Exception:  # noqa: BLE001
                mic = ""
        out = (s.get("out") or "").strip() or device_util.default_out_spec()
        if not out:
            try:
                outs = device_util.list_outputs()
                out = outs[0] if outs else ""
            except Exception:  # noqa: BLE001
                out = ""
        return mic, out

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
        name = user_settings.normalize_preset(name)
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
        running client (control file).  Changes that the client only reads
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
            info = _http_json(url + "/health", timeout=2.0)
            if info and info.get("ready"):
                return url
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
    # and the main thread drains it in _drain().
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
        except Exception:
            pass
        if not self._shutdown_done:
            self.after(120, self._drain)

    # ---------- device lists ----------
    def refresh_devices(self):
        """Fill the microphone/output comboboxes from PortAudio.

        Windows: MME devices only (most compatible; full names restored).
        macOS / Linux: all input devices + all output devices, virtual cable
        first.  See device_util.py for the cross-platform logic.
        """
        try:
            mics = device_util.list_inputs()
            outs = device_util.list_outputs()
        except Exception as e:  # noqa: BLE001
            self.say("[devices] не удалось получить список: %r" % (e,))
            return
        self.mic_box.configure(values=mics)
        self.out_box.configure(values=outs)
        # keep current selection if it still exists, otherwise pick a sensible default
        cur = self.mic_var.get().strip()
        if cur not in mics:
            hit = device_util.preferred_mic(mics)
            if hit:
                self.mic_var.set(hit)
        cur_out = self.out_var.get().strip()
        if cur_out not in outs:
            hit = device_util.preferred_output(outs)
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
            info = _http_json(u + "/health", timeout=1.0)
            if info and info.get("ready"):
                return str(info.get("voice") or "")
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
            self.voice_info.configure(
                text="Голосов пока нет — установите голос во вкладке «Установка» "
                     "или нажмите «Добавить голос» / «Создать голос».")
            return
        base = {"titan_medium": "TITAN Medium", "rvc_v2_official": "RVC v2 official"}.get(
            v.get("base", ""), v.get("base") or "—")
        src = {"mimicore-trainer": "обучен RVC v2", "rvc-cloud-trainer": "обучен здесь (Colab)",
               "rvc-vl-trainer": "обучен здесь (Colab)",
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

        try:
            idx, name = device_util.resolve(spec, "input")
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
            st.stop()
            st.close()
            p = peak[0]
            if p > 0.05:
                msg = "OK: микрофон слышит (пик %.2f)" % p
            elif p > 0.005:
                msg = "ТИХО: пик %.3f — проверь громкость/усиление микрофона" % p
            else:
                msg = "ТИШИНА: микрофон не даёт звука (пик %.3f). Проверь кнопку mute на гарнитуре, " \
                      "разрешение на микрофон в системе и переподключи USB." % p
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
        self._watchdog_fails = 0
        self._cloud_rounds = 0
        self._cloud_attempts = 0
        self._last_health_ok = time.time()
        # read Tk variables on the UI thread; worker threads must not touch Tk
        self.settings = user_settings.save(self._read_ui_settings())
        s = self.settings
        eff_mic, eff_out = self._effective_devices()
        self._job = {
            "mode": s["mode"],
            "prefer_local": s["mode"] == "local",
            "cloud_only": s["mode"] == "cloud",
            "monitor": bool(s["monitor"]),
            "sens": s["sensitivity"],
            "vol": "%d%%" % round(s["out_gain"] * 100),
            "out_gain": s["out_gain"],
            "mic_gain": s["mic_gain"],
            "mic": eff_mic,
            "out": eff_out,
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
            info = _http_json(url + "/health", timeout=4)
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
        """Colab bring-up: T4 -> tunnel -> bootstrap (scripts, models, voice) -> server."""
        self.say("=== 1/3  Поднимаю Colab T4 (перебор аккаунтов) и туннель (1–3 мин) ===")
        voice = self._job.get("voice") or ""
        exclude = self.active_account if self._failover_pending else 0
        hint = self._preferred_account or (0 if exclude else (self.active_account or self._read_active_account()))
        res = wc.bringup(hint, voice, log=self.say, exclude=exclude, parallel=True,
                         should_stop=lambda: self.shutdown_request.is_set() or not self.running)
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

    # ---------- watchdog ----------
    def _watchdog_tick(self, url: str, client_alive: bool, fails: int,
                       stopped: bool) -> tuple[str, int]:
        """One watchdog probe -> (decision, new_fails).

        Pure wrapper around ``watchdog.watchdog_decide``; separated from the
        thread loop so the state transitions can be unit-tested without a
        network (see voice/tools/smoke_watchdog.py).  For cloud/auto URLs a
        dead server OR a dead tunnel counts as failure: the T4 may have been
        stopped by Colab for inactivity, or the SSH tunnel may have dropped.
        """
        health_ok = self._health_ok(url)
        tunnel_ok = True
        if url == CLOUD_URL:
            try:
                tunnel_ok = wc.tunnel_listening(CLOUD_PORT)
            except Exception:  # noqa: BLE001
                tunnel_ok = False
        decision = watchdog.watchdog_decide(health_ok, tunnel_ok, client_alive,
                                            fails, stopped,
                                            fail_threshold=WATCHDOG_FAIL_THRESHOLD)
        if decision == watchdog.DEC_OK:
            self._last_health_ok = time.time()
            return decision, 0
        if decision == watchdog.DEC_WAIT:
            return decision, fails + 1
        if decision == watchdog.DEC_FAILOVER:
            return decision, fails + 1
        return decision, fails

    def _watch_cloud(self, url: str, client: subprocess.Popen, gen: int = 0):
        """Watch the cloud server; on persistent failure ask _run to fail over.

        Colab T4 runtimes are killed after ~10–30 min of inactivity or can drop
        at any time.  The watchdog probes /health + the SSH tunnel every
        WATCHDOG_INTERVAL seconds; after WATCHDOG_FAIL_THRESHOLD consecutive dead
        probes it sets ``failover_request`` -> ``_run`` kills the tunnel, marks
        the account as failed (cooldown) and brings up a NEW T4, trying the
        other accounts first, then re-syncs models/voice and restarts the
        client.  A user Stop is never overridden.  Client-process crashes are
        left to ``_run``'s bounded restart logic (``_wait_client`` notices the
        exit immediately), so the two paths never fight over the client.
        """
        fails = 0
        while True:
            if gen != self._watch_gen or not self.running or self.shutdown_request.is_set():
                return
            # sleep in small slices so Stop / a new client session reacts immediately
            t0 = time.time()
            while time.time() - t0 < WATCHDOG_INTERVAL:
                if gen != self._watch_gen or not self.running or self.shutdown_request.is_set():
                    return
                time.sleep(0.25)
            if gen != self._watch_gen or not self.running or self.shutdown_request.is_set():
                return
            alive = client.poll() is None
            decision, fails = self._watchdog_tick(url, alive, fails,
                                                  stopped=self.shutdown_request.is_set() or not self.running)
            if decision == watchdog.DEC_OK:
                continue
            if decision == watchdog.DEC_WAIT:
                self.say("[watch] сервер Colab не ответил (%d/%d)…" % (fails, WATCHDOG_FAIL_THRESHOLD))
                continue
            if decision == watchdog.DEC_STOP:
                return
            if decision == watchdog.DEC_CLIENT_DEAD:
                # _wait_client sees poll() immediately and _run restarts the
                # client (bounded by CLIENT_MAX_RESTARTS) or fails over.
                return
            if gen != self._watch_gen:
                return
            # DEC_FAILOVER: server or tunnel is gone (not a user stop)
            self.say("[watch] сервер Colab потерян (health/tunnel, %d/%d) — ищу новый T4…"
                     % (fails, WATCHDOG_FAIL_THRESHOLD))
            self.failover_request.set()
            return

    def add_account(self):
        """Open a browser OAuth flow to sign in one more Google account."""
        if self.account_adding:
            return
        self.account_adding = True
        self.btn_add_acc.configure(state="disabled")
        self.q.put(("status", "Добавляю Google-аккаунт…"))
        threading.Thread(target=self._add_account_worker, daemon=True).start()

    def _login_python(self) -> str:
        """Interpreter that can run tools/login_helper.py (colab_cli + google-auth).

        Prefer the interpreter that actually has colab_cli/keyring/google-auth
        installed: the bundled runtime (packaged build), the legacy pycolab
        venv (dev checkout), or the current interpreter.  ``wc.python_for_colab``
        already encodes that order; verify the imports before using it.
        """
        cands = [wc.python_for_colab(), sys.executable, PYCOLAB_PY]
        for rel in ((("runtime", "python", "python.exe"), ("runtime", "python", "Scripts", "python.exe"))
                    if os.name == "nt" else
                    (("runtime", "python", "bin", "python3"), ("runtime", "python", "bin", "python"))):
            cands.append(os.path.join(WS, *rel))

        def can_import(py: str) -> bool:
            try:
                r = subprocess.run([py, "-c", "import colab_cli, keyring, google_auth_oauthlib"],
                                   capture_output=True, timeout=20, **_hidden_kwargs())
                return r.returncode == 0
            except Exception:  # noqa: BLE001
                return False

        seen = set()
        for py in cands:
            if not py or py in seen or not os.path.isfile(py):
                continue
            seen.add(py)
            if can_import(py):
                return py
        return wc.python_for_colab()

    def _add_account_worker(self):
        proc = None
        try:
            py = self._login_python()
            if not os.path.isfile(LOGIN_HELPER):
                self.say("[login] не найден login_helper: %s" % LOGIN_HELPER)
                self.q.put(("status", "Вход в Google недоступен"))
                return
            if not os.path.isfile(py):
                self.say("[login] не найден python для входа (colab-cli / google-auth): %s" % py)
                self.q.put(("status", "colab-cli не установлен"))
                return
            n = wc.next_account_number()
            port = 18765 + int(n)  # one loopback port per account slot
            self.say(f"=== Добавляю Colab-аккаунт №{n}: открою браузер с входом Google ===")
            self.say(f"[login] python: {py}")
            proc = subprocess.Popen(
                [py, "-u", LOGIN_HELPER, "--account", str(n), "--port", str(port), "--wait", "600"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0,
                env=dict(os.environ, PYTHONIOENCODING="utf-8"), **_hidden_kwargs())
            self.login_proc = proc
            self._kill_login = False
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
        voice = self._job.get("voice") or voices.default_voice() or ""
        if voice:
            env["RVC_VOICE"] = voice
            env["RVC_BOOT_VOICE"] = voice
            self.say("[local] голос: %s" % voice)
        up = subprocess.Popen(
            [sys.executable, "-u", LOCAL_UP],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0, env=env,
            **(_hidden_kwargs()))
        self.up_proc = up
        self._pump(up, "[local]")
        rc = up.wait()
        return rc == 0

    def _rust_client_path(self) -> str:
        """Path of the Rust client binary for this OS (dev target or runtime/bin)."""
        for p in (
            RUST_CLIENT,
            os.path.join(WS, "runtime", "bin", "rvc-client.exe" if os.name == "nt" else "rvc-client"),
            os.path.join(HERE, "rvc-client.exe" if os.name == "nt" else "rvc-client"),
        ):
            if os.path.isfile(p):
                return p
        return ""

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
        rust = self._rust_client_path()
        if rust:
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
            self.say("Клиент: %s (Rust, ~10 МБ ОЗУ)" % os.path.basename(rust))
            proc = subprocess.Popen(
                [rust], env=env,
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
        # Kill stray client processes of THIS app only (a previous client that
        # survived a crash).  Never touch another app's client (e.g. the legacy
        # rvc-cloud install or a second VirtualLive copy): the command line
        # must reference our voice/ dir or our runtime/bin/rvc-client.
        try:
            if os.name == "nt":
                here = os.path.abspath(HERE)
                run_bin = os.path.join(os.path.abspath(WS), "runtime", "bin", "rvc-client")
                ps = (
                    "$h = %s; $r = %s; "
                    "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -and "
                    "($_.CommandLine -like ('*' + $h + '*') -or $_.CommandLine -like ('*' + $r + '*')) -and "
                    "$_.CommandLine -match 'client_rvc|rvc-client' } | "
                    "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
                ) % ("'" + here.replace("'", "''") + "'", "'" + run_bin.replace("'", "''") + "'")
                subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                               capture_output=True, **(_hidden_kwargs()))
            else:
                import re as _re
                here = os.path.abspath(HERE)
                run_bin = os.path.join(os.path.abspath(WS), "runtime", "bin", "rvc-client")
                pat = "%s.*(client_rvc|rvc-client)|%s" % (_re.escape(here), _re.escape(run_bin))
                subprocess.run(["pkill", "-f", pat], capture_output=True, timeout=10)
        except Exception:  # noqa: BLE001
            pass

    def _wait_client(self, client: subprocess.Popen, watch_cloud: bool, gen: int = 0):
        """Pump client output while watching the server; recover automatically.

        Colab T4 runtimes can die from inactivity or network drops.  While the
        cloud server is in use, ``_watch_cloud`` probes /health + the tunnel; if
        the server/tunnel is gone it sets ``failover_request`` so ``_run`` brings
        up a NEW T4 (trying the other accounts first).  A client exit is handled
        by ``_run``'s bounded restart.  Nothing reconnects after a user Stop.
        """
        import threading as _th
        if watch_cloud and AUTOSWITCH:
            _th.Thread(target=self._watch_cloud, args=(CLOUD_URL, client, gen), daemon=True).start()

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
            client_restarts = 0
            reuse_server = False
            while self.running and not self.shutdown_request.is_set():
                self._watch_gen += 1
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
                    self._cloud_rounds = 0
                    reuse_server = False
                    try:
                        wc.kill_tunnel(CLOUD_PORT)
                    except Exception:  # noqa: BLE001
                        pass
                url = None
                on_cloud = False
                if reuse_server and self.active_url and self._health_ok(self.active_url):
                    # client-only restart: the server is still alive, do not
                    # re-run bring-up/session checks, just start the client again
                    url = self.active_url
                    on_cloud = url == CLOUD_URL
                    reuse_server = False
                elif use_local:
                    ui_modern.set_status(self, "Поднимаю локальный сервер на GPU…", "run")
                    if self._local_up():
                        url = LOCAL_URL
                        self.active_url = LOCAL_URL
                    reuse_server = False
                else:
                    if not self.active_account:
                        self.active_account = self._read_active_account()
                    self._last_cloud_error = ""
                    self._last_cloud_stage = ""
                    if self._cloud_up():
                        url = self.active_url or CLOUD_URL
                        on_cloud = True
                        self._cloud_rounds = 0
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
                client_started = time.time()
                self._watchdog_fails = 0
                self._wait_client(client, watch_cloud=on_cloud, gen=self._watch_gen)
                ran = time.time() - client_started
                if self.shutdown_request.is_set() or not self.running:
                    return
                if self.restart_client_request.is_set():
                    self.restart_client_request.clear()
                    # client-only restart (device/monitor/sensitivity changed):
                    # reuse the live server instead of re-running bring-up.
                    reuse_server = True
                    self.say("[settings] клиент перезапущен с новыми настройками (сервер жив)")
                    continue
                if self.restart_all_request.is_set():
                    self.say("[mode] переключаю режим…")
                    continue
                if self.failover_request.is_set():
                    # The Colab runtime or tunnel died. Drop the dead tunnel and
                    # try another account; the old one is put on a cooldown.
                    now = time.time()
                    if now - last_failover_ts > 900:
                        failover_rounds = 0  # a long healthy run resets the counter
                    last_failover_ts = now
                    failover_rounds += 1
                    dead_account = self.active_account
                    if dead_account:
                        try:
                            wc.mark_failed(dead_account, 300)
                        except Exception:  # noqa: BLE001
                            pass
                    try:
                        wc.kill_tunnel(CLOUD_PORT)
                    except Exception as exc:  # noqa: BLE001
                        self.say("[watch] не удалось закрыть старый туннель: %r" % (exc,))
                    if on_cloud:
                        self._cloud_rounds += 1
                    self.say("=== Сервер Colab потерян — ищу новый T4 (попытка %d/%d) ==="
                             % (failover_rounds, CLOUD_MAX_ROUNDS))
                    client_restarts = 0
                    reuse_server = False
                    # Prefer another account on the next bring-up.
                    self._failover_pending = True
                    if failover_rounds > CLOUD_MAX_ROUNDS:
                        # Do not spin forever: fall back to the local GPU in auto
                        # mode, stop in cloud-only mode.
                        if cloud_only:
                            self._fail("Colab-сессия нестабильна. Переключи режим на «Авто» или «Локально».")
                            return
                        self.say("[watch] слишком много переключений — перехожу на локальную GPU")
                        self._failover_pending = False
                        use_local = True
                        failover_rounds = 0
                        self._preferred_account = 0
                        continue
                    delay = watchdog.backoff_delay(failover_rounds - 1, base=3.0, cap=20.0)
                    self.say("[watch] пауза %.0f с перед новым подъёмом T4…" % delay)
                    t0 = time.time()
                    while time.time() - t0 < delay:
                        if self.shutdown_request.is_set() or not self.running:
                            return
                        time.sleep(0.25)
                    continue
                if self.running:
                    # The client exited on its own while the server is still
                    # healthy (device unplugged, client crash, audio error):
                    # restart it automatically with a bounded retry count.
                    restarts = client_restarts
                    action = watchdog.client_restart_decide(
                        ran, restarts, self.shutdown_request.is_set() or not self.running,
                        max_restarts=CLIENT_MAX_RESTARTS, min_uptime=MIN_CLIENT_UPTIME)
                    if action == watchdog.RESTART:
                        if ran >= MIN_CLIENT_UPTIME:
                            restarts = 0
                        client_restarts = restarts + 1
                        self.say("=== Клиент завершился (работал %.0f с) — перезапускаю (%d/%d) ==="
                                 % (ran, client_restarts, CLIENT_MAX_RESTARTS))
                        ui_modern.set_status(self, "Клиент перезапускается…", "run")
                        reuse_server = True
                        time.sleep(1.0)
                        continue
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

    def shutdown(self):
        """Остановить всё, сохранить настройки, закрыть лог (вызывает оболочка)."""
        if self._shutdown_done:
            return
        self._shutdown_done = True
        self.shutdown_request.set()
        try:
            if self._save_timer is not None:
                try:
                    self.after_cancel(self._save_timer)
                except Exception:  # noqa: BLE001
                    pass
                self._save_timer = None
            self._save_settings_now()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.stop()
        except Exception:  # noqa: BLE001
            pass
        # The tunnel is local transport: close it when this tab shuts down.
        # The remote Colab T4 session itself is NOT stopped here (it may be
        # shared with the Face Swap tab and is released by Colab on timeout).
        try:
            wc.kill_tunnel(CLOUD_PORT)
        except Exception:  # noqa: BLE001
            pass
        try:
            self._log_file.close()
        except Exception:
            pass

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
        self.shutdown()
        try:
            self.destroy()
        except Exception:  # noqa: BLE001
            pass


def main(argv=None) -> int:
    """Standalone launcher: python voice/voice_tab.py [--autostart ...]."""
    import argparse

    ap = argparse.ArgumentParser(description="VirtualLive — голос (RVC v2)")
    ap.add_argument("--autostart", action="store_true", help="start the voice immediately on launch")
    ap.add_argument("--local", action="store_true", help="use the local GPU server (skip Colab)")
    ap.add_argument("--cloud", action="store_true", help="use Colab T4 only (no local fallback)")
    ap.add_argument("--monitor", action="store_true", help="also play the converted voice to the default output (hear yourself)")
    args = ap.parse_args(argv)

    ui_modern.apply_theme()
    root = ctk.CTk(fg_color=ui_modern.BG)
    root.title("VirtualLive — голос")
    root.geometry("1120x860")
    root.minsize(1000, 740)
    try:
        icon = os.path.join(HERE, "rvc.ico")
        if os.path.isfile(icon):
            root.iconbitmap(default=icon)
    except Exception:  # noqa: BLE001
        pass
    tab = VoiceTab(root)
    tab.pack(fill="both", expand=True)

    def _close():
        tab.shutdown()
        try:
            root.destroy()
        except Exception:  # noqa: BLE001
            pass

    root.protocol("WM_DELETE_WINDOW", _close)
    if args.local:
        tab._load_mode("local")
    if args.cloud:
        tab._load_mode("cloud")
    if args.monitor:
        tab.monitor_var.set(True)
        tab._apply_live_settings()
    if args.autostart:
        root.after(800, tab.start)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
