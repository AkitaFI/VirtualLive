# -*- coding: utf-8 -*-
"""Dialogs for the voice library and voice training (Tk).

  VoiceStudio   - "Create voice": collect recordings (mic / files / folder),
                  choose quality/epochs, start training on the Colab T4, watch
                  progress and install the result.
  AddVoiceDialog - import an existing voice: from a .mimivoice/.zip file, a
                  folder, or (Windows, optional) an installed standard RVC app.

The heavy lifting lives in voices.py and train_manager.py; these are only UI.
English is the default; Russian is one click away in the shell sidebar.  The
dialogs are plain Tk, so they are styled with the monochrome palette from
``vl.theme`` (flat dark surfaces, white accents, no violet/cyan).
"""
from __future__ import annotations

import os
import queue
import shutil
import sys
import tempfile
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

HERE = os.path.dirname(os.path.abspath(__file__))
WS = os.path.dirname(HERE)
for _p in (HERE, WS):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from vl import i18n, theme  # noqa: E402

import device_util  # noqa: E402
import train_manager as tm  # noqa: E402
import voices  # noqa: E402
import colab_runtime as wc  # noqa: E402

BG = theme.BG
PANEL = theme.CARD
FG = theme.FG
DIM = theme.DIM
ACCENT = theme.PRIMARY_FILL
FONT = theme.UI_FONT
MONO = theme.MONO_FONT

QUALITY_LABELS = [tm.QUALITY[k]["label"] + " — " + tm.QUALITY[k]["note"] for k in tm.QUALITY_ORDER]


def _quality_label(k: str) -> str:
    """Localised quality label for a train_manager QUALITY key."""
    return i18n.tr(tm.QUALITY[k]["label"]) + " — " + i18n.tr(tm.QUALITY[k]["note"])


def _quality_labels() -> list[str]:
    return [_quality_label(k) for k in tm.QUALITY_ORDER]


def _style_dialog(win: tk.Toplevel, title: str, geometry: str):
    win.title(title)
    win.geometry(geometry)
    win.configure(bg=BG)
    win.transient(win.master)
    try:
        win.grab_set()
    except Exception:
        pass


def _style_ttk(win: tk.Toplevel) -> None:
    """Monochrome ttk styling for the dialogs (black surfaces, white pills)."""
    try:
        st = ttk.Style(win)
        try:
            st.theme_use("clam")
        except Exception:
            pass
        st.configure(".", background=BG, foreground=FG, fieldbackground=theme.INPUT_BG,
                     bordercolor=theme.BORDER, lightcolor=theme.BORDER, darkcolor=theme.BORDER,
                     troughcolor=theme.CARD_3, focuscolor=theme.BORDER_STRONG,
                     font=(FONT, 10))
        st.configure("TFrame", background=BG)
        st.configure("TLabel", background=BG, foreground=FG)
        st.configure("Status.TLabel", background=BG, foreground=DIM)
        st.configure("TLabelframe", background=BG, foreground=DIM,
                     bordercolor=theme.BORDER, relief="solid")
        st.configure("TLabelframe.Label", background=BG, foreground=DIM, font=(FONT, 10, "bold"))
        st.configure("TButton", background=theme.BTN_FILL, foreground=FG,
                     bordercolor=theme.BTN_BORDER, focusthickness=0, padding=(12, 6),
                     relief="flat", font=(FONT, 10, "bold"))
        st.map("TButton",
               background=[("disabled", theme.CARD), ("pressed", theme.CARD_3), ("active", theme.BTN_HOVER)],
               foreground=[("disabled", theme.DIM_2), ("active", FG)])
        st.configure("Accent.TButton", background=theme.PRIMARY_FILL, foreground=theme.PRIMARY_TEXT,
                     bordercolor=theme.PRIMARY_FILL, padding=(14, 7), font=(FONT, 10, "bold"))
        st.map("Accent.TButton",
               background=[("disabled", theme.CARD_3), ("pressed", theme.PRIMARY_PRESS),
                           ("active", theme.PRIMARY_HOVER)],
               foreground=[("disabled", theme.DIM), ("active", theme.PRIMARY_TEXT)])
        st.configure("TEntry", fieldbackground=theme.INPUT_BG, foreground=FG,
                     insertcolor=FG, bordercolor=theme.INPUT_BORDER, padding=5)
        st.configure("TCombobox", fieldbackground=theme.INPUT_BG, background=theme.CARD_2,
                     foreground=FG, arrowcolor=FG, bordercolor=theme.INPUT_BORDER,
                     selectbackground=theme.CARD_3, selectforeground=FG, padding=4)
        st.map("TCombobox", fieldbackground=[("readonly", theme.INPUT_BG)],
               foreground=[("readonly", FG)], selectbackground=[("readonly", theme.INPUT_BG)],
               selectforeground=[("readonly", FG)])
        st.configure("TSpinbox", fieldbackground=theme.INPUT_BG, foreground=FG,
                     arrowcolor=FG, bordercolor=theme.INPUT_BORDER, padding=4)
        st.configure("TProgressbar", background=theme.PROGRESS_FILL, troughcolor=theme.PROGRESS_TRACK,
                     bordercolor=theme.PROGRESS_TRACK, lightcolor=theme.PROGRESS_FILL,
                     darkcolor=theme.PROGRESS_FILL, thickness=8)
        st.configure("TCheckbutton", background=BG, foreground=FG)
        st.configure("TRadiobutton", background=BG, foreground=FG)
    except Exception:
        pass


def _resolve_mic(spec: str):
    """Resolve 'Name@MME' / index / name -> (device_index or None, name)."""
    try:
        return device_util.resolve(spec, "input")
    except Exception:
        return None, None


# --------------------------------------------------------------------------- #
# Add voice (import)
# --------------------------------------------------------------------------- #
class AddVoiceDialog(tk.Toplevel):
    def __init__(self, app):
        super().__init__(app)
        self.app = app
        _style_dialog(self, i18n.tr("Добавить голос"), "680x460")
        _style_ttk(self)
        self.found: list[dict] = []
        self._q: queue.Queue = queue.Queue()
        self._closed = False
        self._build()
        self._scan()
        self.after(100, self._drain)

    def _post(self, fn):
        """Schedule fn on the Tk thread (safe from workers; never calls Tk directly)."""
        self._q.put(fn)

    def _drain(self):
        if self._closed:
            return
        try:
            while True:
                fn = self._q.get_nowait()
                fn()
        except queue.Empty:
            pass
        except Exception as e:  # noqa: BLE001
            self.app.say(i18n.tr("[voices] ошибка окна: %r") % (e,))
        self.after(100, self._drain)

    def destroy(self):
        self._closed = True
        super().destroy()

    def _build(self):
        tk.Label(self, text=i18n.tr("Добавить готовый голос"), bg=BG, fg=FG,
                 font=(FONT, 14, "bold")).pack(anchor="w", padx=18, pady=(16, 2))
        tk.Label(
            self,
            text=i18n.tr("RVC-голос = папка/архив с voice.onnx, index.npy, rvc.json "
                         "(голоса из стандартного приложения или любого RVC v2 48k)."),
            bg=BG, fg=DIM, font=(FONT, 9), justify="left", wraplength=630,
        ).pack(anchor="w", padx=18)

        box = ttk.Frame(self)
        box.pack(fill="both", expand=True, padx=18, pady=12)
        tk.Label(
            box,
            text=i18n.tr("Найдены в стандартном приложении на этом ПК:") if voices.standard_voices_root()
            else i18n.tr("Голоса из стандартного приложения (если установлено на этом ПК):"),
            bg=BG, fg=FG, font=(FONT, 10),
        ).pack(anchor="w")
        self.listbox = tk.Listbox(box, bg=theme.INPUT_BG, fg=FG,
                                  selectbackground=theme.PRIMARY_FILL, selectforeground=theme.PRIMARY_TEXT,
                                  height=8, font=(MONO, 10), relief="flat",
                                  highlightthickness=1, highlightbackground=theme.BORDER,
                                  highlightcolor=theme.BORDER_STRONG, activestyle="none")
        self.listbox.pack(fill="both", expand=True, pady=(6, 8))
        self.scan_label = tk.Label(box, text=i18n.tr("сканирую…"), bg=BG, fg=DIM,
                                   font=(FONT, 9))
        self.scan_label.pack(anchor="w")

        row = ttk.Frame(self)
        row.pack(fill="x", padx=18, pady=(0, 8))
        self.btn_import_mm = ttk.Button(row, text=i18n.tr("Импортировать выбранный из стандартного приложения"),
                                        command=self._import_selected, style="Accent.TButton")
        self.btn_import_mm.pack(side="left")
        ttk.Button(row, text=i18n.tr("Файл .mimivoice / .zip…"),
                   command=self._import_file).pack(side="left", padx=8)
        ttk.Button(row, text=i18n.tr("Папка с голосом…"),
                   command=self._import_folder).pack(side="left")

        row2 = ttk.Frame(self)
        row2.pack(fill="x", padx=18, pady=(0, 16))
        ttk.Label(row2, text=i18n.tr("Название (необязательно):")).pack(side="left")
        self.name_var = tk.StringVar(value="")
        ttk.Entry(row2, textvariable=self.name_var, width=30).pack(side="left", padx=8)
        ttk.Button(row2, text=i18n.tr("Закрыть"), command=self.destroy).pack(side="right")

    def _scan(self):
        def work():
            try:
                found = voices.scan_standard()
                already = {v["id"] for v in voices.list_voices()}
            except Exception as e:  # noqa: BLE001
                found, already = [], set()
                self.app.say(i18n.tr("[voices] скан стандартного приложения: %r") % (e,))
            self._post(lambda: self._show(found, already))

        threading.Thread(target=work, daemon=True).start()

    def _show(self, found, already):
        self.found = found
        self.listbox.delete(0, "end")
        n_new = 0
        for v in found:
            base = v.get("base") or ""
            ep = v.get("epochs") or ""
            f0 = v.get("f0_median") or ""
            reg = v.get("register") or ""
            extra = ", ".join(str(x) for x in (
                base,
                (str(ep) + i18n.tr(" эп.")) if ep else "",
                reg,
                (str(f0) + i18n.tr(" Гц")) if f0 else "") if x)
            mark = i18n.tr("  [уже добавлен]") if v["id"] in already else ""
            self.listbox.insert("end", "%s  —  %s%s" % (v["name"], extra, mark))
            if v["id"] not in already:
                n_new += 1
        if not found:
            self.scan_label.configure(
                text=i18n.tr("Голоса стандартного приложения не найдены (или приложение не установлено). "
                             "Импортируй файл .mimivoice/.zip или папку."))
            self.btn_import_mm.configure(state="disabled")
        else:
            self.scan_label.configure(
                text=i18n.tr("Найдено: %d, новых: %d. Выбери и нажми «Импортировать».")
                % (len(found), n_new))
            if n_new == 0:
                self.btn_import_mm.configure(state="disabled")

    def _do_import(self, source: str, default_name: str | None = None):
        name = self.name_var.get().strip() or default_name
        try:
            res = voices.import_voice(source, name=name, make_default=True)
        except Exception as e:  # noqa: BLE001
            messagebox.showerror(i18n.tr("Добавить голос"),
                                 i18n.tr("Не удалось импортировать:\n%s") % e, parent=self)
            return
        self.app.say(i18n.tr("[voices] добавлен голос: %s (%s)") % (res["name"], res["id"]))
        self.app.q.put(("status_pair", ("Голос добавлен: %s" % res["name"],
                                        "Voice added: %s" % res["name"], "ok")))
        self.app.refresh_voices(select=res["id"])
        self.destroy()

    def _import_selected(self):
        sel = self.listbox.curselection()
        if not sel:
            messagebox.showinfo(i18n.tr("Добавить голос"), i18n.tr("Выбери голос в списке."), parent=self)
            return
        v = self.found[sel[0]]
        self._do_import(v["path"], default_name=v["name"])

    def _import_file(self):
        path = filedialog.askopenfilename(
            parent=self, title=i18n.tr("Выбери файл голоса"),
            filetypes=[(i18n.tr("Голос RVC / архив"), "*.mimivoice *.zip"),
                       (i18n.tr("Все файлы"), "*.*")])
        if path:
            self._do_import(path)

    def _import_folder(self):
        path = filedialog.askdirectory(
            parent=self, title=i18n.tr("Выбери папку с голосом (где лежит voice.onnx)"))
        if path:
            self._do_import(path)


# --------------------------------------------------------------------------- #
# Training studio
# --------------------------------------------------------------------------- #
class VoiceStudio(tk.Toplevel):
    def __init__(self, app):
        super().__init__(app)
        self.app = app
        _style_dialog(self, i18n.tr("Создать голос — обучение"), "880x720")
        _style_ttk(self)
        self.session: tm.TrainSession | None = None
        self.recording = False
        self._rec_stop = threading.Event()
        self._rec_chunks = []
        self._rec_sr = 0
        self._rec_thread = None
        self._tmpdir = tempfile.mkdtemp(prefix="rvc_voice_studio_")
        self._files: list[dict] = []
        self._closed = False
        self._q: queue.Queue = queue.Queue()
        self._log_shown = 0
        self._build()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(200, self._tick)

    def _post(self, fn):
        """Schedule fn on the Tk thread (safe from worker threads)."""
        self._q.put(fn)

    def _drain(self):
        try:
            while True:
                fn = self._q.get_nowait()
                fn()
        except queue.Empty:
            pass
        except Exception as e:  # noqa: BLE001
            self._say(i18n.tr("ошибка окна обучения: %r") % (e,))

    # ---------- layout ----------
    def _build(self):
        tk.Label(self, text=i18n.tr("Создать новый голос (RVC v2, 48 кГц, база TITAN Medium)"),
                 bg=BG, fg=FG, font=(FONT, 14, "bold")).pack(anchor="w", padx=18, pady=(14, 0))
        tk.Label(
            self,
            text=i18n.tr("Нужно 3–15 минут чистой речи одного человека: читай текст или говори свободно, "
                         "без музыки, эха и других голосов. Записи с микрофона или файлы (.wav/.mp3/.flac/.ogg/.m4a)."),
            bg=BG, fg=DIM, font=(FONT, 9), wraplength=830, justify="left",
        ).pack(anchor="w", padx=18, pady=(2, 8))

        # --- name row
        top = ttk.Frame(self)
        top.pack(fill="x", padx=18, pady=4)
        ttk.Label(top, text=i18n.tr("Название голоса:")).pack(side="left")
        self.name_var = tk.StringVar(value="")
        self.name_entry = ttk.Entry(top, textvariable=self.name_var, width=34)
        self.name_entry.pack(side="left", padx=8)
        ttk.Label(top, text=i18n.tr("(например: «Мой голос»)"), style="Status.TLabel").pack(side="left")

        # --- recordings
        rec = ttk.LabelFrame(self, text="  " + i18n.tr("Записи") + "  ")
        rec.pack(fill="both", expand=True, padx=18, pady=8)
        self.files_box = tk.Listbox(rec, bg=theme.INPUT_BG, fg=FG,
                                    selectbackground=theme.PRIMARY_FILL, selectforeground=theme.PRIMARY_TEXT,
                                    height=7, font=(MONO, 9), relief="flat",
                                    highlightthickness=1, highlightbackground=theme.BORDER,
                                    highlightcolor=theme.BORDER_STRONG, activestyle="none")
        self.files_box.pack(fill="both", expand=True, padx=10, pady=(8, 6))
        btns = ttk.Frame(rec)
        btns.pack(fill="x", padx=10, pady=(0, 8))
        self.btn_rec = ttk.Button(btns, text=i18n.tr("🎤 Записать с микрофона"),
                                  command=self._toggle_record, style="Accent.TButton")
        self.btn_rec.pack(side="left")
        ttk.Button(btns, text=i18n.tr("📁 Добавить файлы…"), command=self._add_files).pack(side="left", padx=8)
        ttk.Button(btns, text=i18n.tr("📂 Добавить папку…"), command=self._add_folder).pack(side="left")
        ttk.Button(btns, text=i18n.tr("🗑 Убрать выбранное"),
                   command=self._remove_selected).pack(side="left", padx=8)
        self.stats_label = tk.Label(rec, text=i18n.tr("Пока нет записей."), bg=BG, fg=DIM,
                                    font=(FONT, 9), anchor="w", justify="left")
        self.stats_label.pack(fill="x", padx=10, pady=(0, 10))

        # --- options
        opt = ttk.LabelFrame(self, text="  " + i18n.tr("Качество обучения") + "  ")
        opt.pack(fill="x", padx=18, pady=8)
        row = ttk.Frame(opt)
        row.pack(fill="x", padx=10, pady=(8, 6))
        ttk.Label(row, text=i18n.tr("Уровень:")).grid(row=0, column=0, sticky="w")
        self.quality_var = tk.StringVar(value=_quality_label("good"))
        self.quality_box = ttk.Combobox(row, textvariable=self.quality_var, width=52,
                                        values=_quality_labels(), state="readonly")
        self.quality_box.grid(row=0, column=1, sticky="w", padx=8)
        self.quality_box.bind("<<ComboboxSelected>>", self._on_quality)
        ttk.Label(row, text=i18n.tr("Эпох:")).grid(row=1, column=0, sticky="w", pady=(6, 0))
        self.epochs_var = tk.IntVar(value=tm.QUALITY["good"]["epochs"])
        self.epochs_spin = ttk.Spinbox(row, from_=10, to=600, increment=10, width=8,
                                       textvariable=self.epochs_var)
        self.epochs_spin.grid(row=1, column=1, sticky="w", padx=8, pady=(6, 0))
        ttk.Label(
            row,
            text=i18n.tr("База: TITAN Medium, обучение на Colab T4. "
                         "Время: 60 эпох ≈ 10–25 мин, 150 ≈ 30–60 мин, 250 ≈ 1–2 ч (зависит от длины записей)."),
            style="Status.TLabel",
        ).grid(row=2, column=1, sticky="w", padx=8, pady=(4, 0))
        self._on_quality()

        # --- actions
        act = ttk.Frame(self)
        act.pack(fill="x", padx=18, pady=(6, 2))
        self.btn_start = ttk.Button(act, text=i18n.tr("▶  Начать обучение"), style="Accent.TButton",
                                    command=self._start)
        self.btn_start.pack(side="left")
        self.btn_cancel = ttk.Button(act, text=i18n.tr("■  Отменить обучение"), command=self._cancel,
                                     state="disabled")
        self.btn_cancel.pack(side="left", padx=8)
        ttk.Button(act, text=i18n.tr("Закрыть"), command=self._on_close).pack(side="right")
        self.state_label = tk.Label(act, text="", bg=BG, fg=FG, font=(FONT, 9))
        self.state_label.pack(side="left", padx=10)
        self.progress = ttk.Progressbar(self, mode="determinate", maximum=100)
        self.progress.pack(fill="x", padx=18, pady=(4, 8))

        self.log = tk.Text(self, bg=theme.TEXTBOX_BG, fg=theme.TEXTBOX_FG, insertbackground=FG,
                           font=(MONO, 9), relief="flat", height=10, wrap="word",
                           highlightthickness=1, highlightbackground=theme.BORDER,
                           highlightcolor=theme.BORDER_STRONG)
        self.log.pack(fill="both", expand=True, padx=18, pady=(0, 14))

    def _say(self, msg: str):
        self.log.insert("end", msg + "\n")
        self.log.see("end")

    # ---------- quality ----------
    def _quality_key(self) -> str:
        label = self.quality_var.get()
        for k in tm.QUALITY_ORDER:
            if label.startswith(tm.QUALITY[k]["label"]) or label.startswith(_quality_label(k)):
                return k
        return "custom"

    def _on_quality(self, _evt=None):
        k = self._quality_key()
        if k != "custom":
            self.epochs_var.set(tm.QUALITY[k]["epochs"])
        self.epochs_spin.configure(state="normal" if k == "custom" else "readonly")

    # ---------- recordings ----------
    def _refresh_files(self):
        self.files_box.delete(0, "end")
        for f in self._files:
            self.files_box.insert("end", "%-11s %6.1f %s   %s" % (
                f["name"], f.get("duration", 0), i18n.tr("с"), f.get("source", "")))
        count = len(self._files)
        dur = sum(f.get("duration", 0) for f in self._files)
        speech = sum(f.get("speech_s", 0) for f in self._files)
        if not count:
            self.stats_label.configure(text=i18n.tr("Пока нет записей."), fg=DIM)
            return
        summary = {"count": count, "duration_s": dur, "speech_s": speech, "files": self._files}
        war = tm.overall_warnings(summary)
        txt = i18n.tr("Записей: %d, всего %.0f с, речи ≈ %.0f с.") % (count, dur, speech)
        if war:
            txt += "\n⚠ " + "\n⚠ ".join(i18n.tr(w) for w in war)
        self.stats_label.configure(text=txt, fg=theme.WARN if war else theme.GOOD)

    def _add_files(self):
        paths = filedialog.askopenfilenames(
            parent=self, title=i18n.tr("Выбери записи голоса"),
            filetypes=[(i18n.tr("Аудио"), "*.wav *.flac *.mp3 *.ogg *.m4a *.aac *.opus *.webm"),
                       (i18n.tr("Все файлы"), "*.*")])
        if paths:
            self._import_paths(list(paths))

    def _add_folder(self):
        folder = filedialog.askdirectory(parent=self, title=i18n.tr("Папка с записями"))
        if not folder:
            return
        paths = []
        for root, _dirs, files in os.walk(folder):
            for n in sorted(files):
                if n.lower().endswith(tm.AUDIO_EXT):
                    paths.append(os.path.join(root, n))
            if len(paths) > 40:
                break
        if not paths:
            messagebox.showinfo(i18n.tr("Записи"), i18n.tr("В папке нет аудиофайлов."), parent=self)
            return
        self._import_paths(paths[:40])

    def _import_paths(self, paths):
        def work():
            for i, p in enumerate(paths):
                try:
                    x, sr = tm.load_mono(p)
                    x = tm.resample_to(x, sr, 48000)
                    x = tm.normalize_audio(x)
                    name = "%03d.wav" % (i + 1)
                    dst = os.path.join(self._tmpdir, "%s_%s" % (time.strftime("%H%M%S"), os.path.basename(p)))
                    tm.write_wav(dst, x, 48000)
                    st = tm.audio_stats(dst)
                    st.update(name=name, size=os.path.getsize(dst), source=os.path.basename(p), path=dst)
                    self._post(lambda st=st: self._add_entry(st))
                except Exception as e:  # noqa: BLE001
                    self._post(lambda p=p, e=e: self._say(
                        i18n.tr("не удалось добавить %s: %r") % (os.path.basename(p), e)))
            self._post(self._refresh_files)

        threading.Thread(target=work, daemon=True).start()

    def _add_entry(self, st):
        st["name"] = "%03d.wav" % (len(self._files) + 1)
        self._files.append(st)
        self._refresh_files()

    def _remove_selected(self):
        if self.session and self.session.state in ("setup", "running", "starting", "importing", "switching"):
            return
        sel = list(self.files_box.curselection())
        for i in reversed(sel):
            if 0 <= i < len(self._files):
                f = self._files.pop(i)
                try:
                    os.remove(f.get("path", ""))
                except OSError:
                    pass
        self._refresh_files()

    # ---------- mic recording ----------
    def _toggle_record(self):
        if self.recording:
            self._rec_stop.set()
            return
        spec = self.app.mic_var.get().strip()
        idx, name = _resolve_mic(spec)
        if idx is None:
            messagebox.showwarning(
                i18n.tr("Запись"),
                i18n.tr("Микрофон не найден: %s\nПроверь выбор микрофона в главном окне.") % spec,
                parent=self)
            return
        self.recording = True
        self._rec_stop.clear()
        self._rec_chunks = []
        self.btn_rec.configure(text=i18n.tr("■ Стоп записи"))
        self._say(i18n.tr("Запись с микрофона: %s — говори текст (нажми «Стоп записи», когда закончишь)…") % name)
        self._rec_thread = threading.Thread(target=self._record_worker, args=(idx,), daemon=True)
        self._rec_thread.start()

    def _record_worker(self, idx):
        try:
            import numpy as np
            import sounddevice as sd
            info = sd.query_devices(idx)
            sr = int(info["default_samplerate"])
            self._rec_sr = sr
            peak = [0.0]
            chunks = []  # worker-local: the Tk thread reads _rec_chunks only

            def cb(indata, frames, t, status):
                y = indata[:, 0].astype(np.float32) / 32768.0
                chunks.append(y.copy())
                p = float(np.abs(y).max()) if y.size else 0.0
                if p > peak[0]:
                    peak[0] = p

            self._rec_chunks = chunks
            st = sd.InputStream(device=idx, samplerate=sr, channels=1, dtype="int16",
                                blocksize=max(256, int(sr * 0.05)), callback=cb)
            st.start()
            t0 = time.time()
            while not self._rec_stop.is_set() and time.time() - t0 < 1800:
                time.sleep(0.1)
            st.stop()
            st.close()
            if not chunks:
                self._post(lambda: self._say(i18n.tr("Запись пустая (микрофон молчит).")))
                return
            x = np.concatenate(chunks)
            dur = x.size / sr
            npeaks = peak[0]
            if npeaks < 0.003:
                self._post(lambda npeaks=npeaks: self._say(
                    i18n.tr("Запись получилась тихой (пик %.4f) — проверь микрофон.") % npeaks))
            x = tm.resample_to(x, sr, 48000)
            x = tm.normalize_audio(x)
            dst = os.path.join(self._tmpdir, "rec_%s.wav" % time.strftime("%H%M%S"))
            tm.write_wav(dst, x, 48000)
            stt = tm.audio_stats(dst)
            stt.update(name="rec", size=os.path.getsize(dst),
                       source=i18n.tr("запись с микрофона (%.0f с)") % dur, path=dst)
            self._post(lambda stt=stt, dur=dur, npeaks=npeaks: (
                self._add_entry(stt),
                self._say(i18n.tr("Записано %.0f с (пик %.2f).") % (dur, npeaks))))
        except Exception as e:  # noqa: BLE001
            self._post(lambda e=e: self._say(i18n.tr("Ошибка записи: %r") % (e,)))
        finally:
            self._post(self._record_done)

    def _record_done(self):
        self.recording = False
        self.btn_rec.configure(text=i18n.tr("🎤 Записать с микрофона"))

    # ---------- training ----------
    def _start(self):
        if self.session and self.session.state in ("setup", "starting", "running", "importing", "switching"):
            return
        if not self._files:
            messagebox.showinfo(i18n.tr("Обучение"),
                                i18n.tr("Сначала добавь записи (микрофон или файлы)."), parent=self)
            return
        name = self.name_var.get().strip() or i18n.tr("Мой голос")
        try:
            epochs = int(self.epochs_var.get())
        except Exception:
            epochs = 150
        if epochs < 10:
            messagebox.showinfo(i18n.tr("Обучение"), i18n.tr("Минимум 10 эпох."), parent=self)
            return
        summary = {"count": len(self._files), "duration_s": sum(f.get("duration", 0) for f in self._files),
                   "speech_s": sum(f.get("speech_s", 0) for f in self._files), "files": self._files}
        if summary["duration_s"] < 60:
            if not messagebox.askyesno(
                    i18n.tr("Обучение"),
                    i18n.tr("Записей всего %.0f с — голос может получиться плохим.\nВсё равно начать?")
                    % summary["duration_s"], parent=self):
                return
        if self.session and self.session.state == "done":
            self.session = None
        self._say(i18n.tr("=== Старт: %s | %d записей, %.0f с | %d эпох ===")
                  % (name, summary["count"], summary["duration_s"], epochs))
        self.btn_start.configure(state="disabled")
        self.btn_cancel.configure(state="normal")
        self.progress.configure(value=0)

        def work():
            try:
                vid = voices.unique_id(voices.slugify(name))
                jid = tm.create_job(vid, name, epochs, 16, self._quality_key())
                for f in self._files:
                    tm.add_audio_file(jid, f["path"])
                url, acc = tm.server_for_training()
                if not url:
                    # no live T4 yet: bring one up via the Colab runtime helper
                    self._post(lambda: self._say(i18n.tr("Colab T4 ещё не поднят — поднимаю (1–3 мин)…")))
                    voice_hint = voices.default_voice()
                    res = wc.bringup(0, voice_hint, log=lambda m: self._post(
                        lambda m=m: self._say("[colab] " + i18n.external(m))))
                    if not res.get("ok"):
                        self._post(lambda res=res: self._fail(
                            i18n.tr("Не удалось поднять Colab T4: %s. Попробуй «▶ Запустить голос» в главном окне.")
                            % res.get("error")))
                        return
                    url, acc = tm.CLOUD_URL, int(res.get("account") or 0)
                self._post(lambda: self._say(i18n.tr("Сервер: %s (аккаунт %s).") % (url, acc)))
                sess = tm.TrainSession(job_id=jid, voice_id=vid, name=name, epochs=epochs, batch=16,
                                       account=acc, server_url=url, make_default=True)
                self.session = sess
                sess.on_change = lambda s: self._post(lambda s=s: self._on_progress(s))
                sess.on_done = lambda s: self._post(lambda s=s: self._on_done(s))
                sess.start()
            except Exception as e:  # noqa: BLE001
                self._post(lambda e=e: self._fail(repr(e)))

        threading.Thread(target=work, daemon=True).start()

    def _fail(self, msg):
        self._say(i18n.tr("ОШИБКА: ") + msg)
        self.state_label.configure(text=i18n.tr("Ошибка"))
        self.btn_start.configure(state="normal")
        self.btn_cancel.configure(state="disabled")

    def _on_progress(self, s: tm.TrainSession):
        # stream new log lines
        shown = getattr(self, "_log_shown", 0)
        while shown < len(s.log):
            self._say(i18n.external(s.log[shown]))
            shown += 1
        self._log_shown = shown
        state = s.state
        if state == "setup":
            self.progress.configure(mode="indeterminate")
            try:
                self.progress.start(12)
            except Exception:
                pass
            self.state_label.configure(text=i18n.tr("Подготовка движка на T4…"))
        elif state in ("starting", "running", "importing", "switching"):
            try:
                self.progress.stop()
            except Exception:
                pass
            self.progress.configure(mode="determinate")
            pct = 0.0
            if s.steps:
                pct = 100.0 * max(0, s.step - 1) / s.steps
            if state == "running" and s.epochs:
                pct += 100.0 * min(s.epoch, s.epochs) / s.epochs / s.steps
            self.progress.configure(value=min(99, pct))
            txt = i18n.tr(state)
            if s.step:
                txt = i18n.tr("шаг %d/%d") % (s.step, s.steps)
            if s.epoch:
                txt += i18n.tr(" | эпоха %d/%d") % (s.epoch, s.epochs)
            if s.eta_s:
                txt += i18n.tr(" | осталось ~%d мин") % max(1, round(s.eta_s / 60))
            self.state_label.configure(text=txt)
        elif state == "failed":
            try:
                self.progress.stop()
            except Exception:
                pass
            self.progress.configure(mode="determinate", value=0)
            self.state_label.configure(text=i18n.tr("Ошибка"))
            self.btn_start.configure(state="normal")
            self.btn_cancel.configure(state="disabled")
            if s.error:
                self._say(i18n.tr("ОШИБКА: ") + i18n.external(s.error))
        elif state == "cancelled":
            try:
                self.progress.stop()
            except Exception:
                pass
            self.progress.configure(mode="determinate", value=0)
            self.state_label.configure(text=i18n.tr("Отменено"))
            self.btn_start.configure(state="normal")
            self.btn_cancel.configure(state="disabled")

    def _on_done(self, s: tm.TrainSession):
        try:
            self.progress.stop()
        except Exception:
            pass
        self.progress.configure(mode="determinate", value=100)
        self.state_label.configure(text=i18n.tr("Готово: %s") % s.name)
        self.btn_start.configure(state="normal")
        self.btn_cancel.configure(state="disabled")
        self._say(i18n.tr("=== ГОТОВО: голос «%s» добавлен и выбран ===") % s.name)
        # after training, recordings are no longer needed in the staging folder
        self.app.refresh_voices(select=s.voice_id)
        if not self._closed:
            self.after(1500, self._offer_close)

    def _offer_close(self):
        if self._closed:
            return
        if messagebox.askyesno(i18n.tr("Обучение"),
                               i18n.tr("Голос установлен. Закрыть окно обучения?"), parent=self):
            self._on_close()

    def _cancel(self):
        if self.session:
            self._say(i18n.tr("Отменяю обучение…"))
            self.session.cancel()
            self.btn_cancel.configure(state="disabled")

    def _tick(self):
        if self._closed:
            return
        self._drain()
        if self.recording:
            try:
                import numpy as np
                if self._rec_chunks:
                    x = np.concatenate(self._rec_chunks[-10:])
                    lvl = float(np.abs(x).max())
                    self.btn_rec.configure(text=i18n.tr("■ Стоп записи   %.2f") % lvl)
            except Exception:
                pass
        self.after(250, self._tick)

    def _on_close(self):
        if self.session and self.session.state in ("setup", "starting", "running", "importing", "switching"):
            if not messagebox.askyesno(i18n.tr("Обучение"),
                                       i18n.tr("Обучение ещё идёт. Отменить его и закрыть окно?"), parent=self):
                return
            self.session.cancel()
            time.sleep(0.2)
        self._closed = True
        self._rec_stop.set()
        try:
            self.destroy()
        except Exception:
            pass
        try:
            shutil.rmtree(self._tmpdir, ignore_errors=True)
        except Exception:
            pass
