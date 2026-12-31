# -*- coding: utf-8 -*-
"""Modern UI for the VirtualLive «Голос» tab (CustomTkinter).

The whole application logic lives in voice_tab.VoiceTab; this module only
builds the tab's widgets inside a parent frame (``build(app, parent=...)``) and
exposes the same public attributes the rest of the tab uses (mic_var, mic_box,
out_var, out_box, buf_var, prefer_local, monitor_var, sens_var, vol_var,
acc_label, btn_add_acc, voice_var, voice_box, voice_info, btn_voice_add,
btn_voice_new, btn_start, btn_stop, btn_mictest, mic_level, status, log, ...).

``build(app)`` without ``parent`` keeps the legacy standalone behaviour (builds
into the root window and sets its title/geometry); ``build(app, parent=frame)``
is the embeddable path used by VoiceTab: no window-level calls are made.

Sections:
  * header: icon + title + connection mode selector (Авто / Colab T4 / Локально)
  * voice: picker + add/train + info
  * sound: mic/out pickers, mic test, sensitivity, mic/output/monitor gain
  * quality: pitch, index rate, protect, buffer + presets (RVC v2 defaults)
  * accounts: Colab accounts list + add
  * log + status bar
"""
from __future__ import annotations

import os
import sys
import tkinter as tk

import customtkinter as ctk

BG = "#0f1115"
CARD = "#171a21"
CARD2 = "#1e222b"
BORDER = "#2a2f3a"
FG = "#e9edf3"
DIM = "#9aa3b2"
ACCENT = "#3b82f6"
ACCENT_HOVER = "#2563eb"
GOOD = "#22c55e"
WARN = "#f59e0b"
BAD = "#ef4444"

# Fonts: Segoe UI on Windows, a sane sans-serif fallback on macOS/Linux.
_FONT = "Segoe UI" if os.name == "nt" else ("Helvetica Neue" if sys.platform == "darwin" else "DejaVu Sans")
_MONO = "Consolas" if os.name == "nt" else ("Menlo" if sys.platform == "darwin" else "DejaVu Sans Mono")


def apply_theme() -> None:
    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("blue")


class CompatCombo(ctk.CTkComboBox):
    """CTkComboBox with the ttk.Combobox index API (current()/index()).

    The launcher and the dialogs were written against ttk.Combobox, which has
    current(i) and index(value); CustomTkinter does not.  This small wrapper
    keeps the old call sites working while giving the modern look.
    """

    def index(self, value) -> int:
        vals = list(self.cget("values") or ())
        try:
            return vals.index(value)
        except ValueError:
            return -1

    def current(self, i=None):
        vals = list(self.cget("values") or ())
        if i is None:
            return self.index(self.get())
        if isinstance(i, int) and 0 <= i < len(vals):
            self.set(vals[i])
        return i


class Section(ctk.CTkFrame):
    """Rounded card with an accent title."""

    def __init__(self, master, title: str, **kw):
        super().__init__(master, fg_color=CARD, corner_radius=14,
                         border_width=1, border_color=BORDER, **kw)
        self.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(self, text=title, font=ctk.CTkFont(family=_FONT, size=12, weight="bold"),
                     text_color=DIM).grid(row=0, column=0, columnspan=2, sticky="w",
                                          padx=16, pady=(12, 6))
        self._row = 1

    def row(self) -> int:
        r = self._row
        self._row += 1
        return r

    def label(self, text: str, row: int | None = None, **kw) -> ctk.CTkLabel:
        r = self.row() if row is None else row
        lbl = ctk.CTkLabel(self, text=text, text_color=FG, anchor="w",
                           font=ctk.CTkFont(family=_FONT, size=12), **kw)
        lbl.grid(row=r, column=0, sticky="w", padx=(16, 8), pady=4)
        return lbl

    def widget(self, w, row: int | None = None, **kw):
        r = self.row() if row is None else row
        w.grid(row=r, column=1, sticky=kw.pop("sticky", "ew"), padx=(0, 16), pady=kw.pop("pady", 4), **kw)
        return w


def build(app, parent=None) -> None:
    """Build the voice tab.

    ``app`` is the VoiceTab (or, in legacy standalone mode, a tk root with the
    launcher methods).  With ``parent`` the UI is built inside that frame with
    no window-level configuration (title/geometry/iconbitmap) -- the shell owns
    the window.  Without ``parent`` the old standalone behaviour is kept.
    """
    if parent is None:
        apply_theme()
        # standalone: build into the root window itself
        if hasattr(app, "title"):
            app.title("VirtualLive — голос")
        if hasattr(app, "geometry"):
            app.geometry("1120x860")
        if hasattr(app, "minsize"):
            app.minsize(1000, 740)
        try:
            app.configure(fg_color=BG)
        except Exception:  # noqa: BLE001
            pass
        try:
            icon = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rvc.ico")
            if os.path.isfile(icon):
                app.iconbitmap(default=icon)
        except Exception:  # noqa: BLE001
            pass
        container = app
    else:
        # embedded in the VirtualLive shell: never touch the window and never
        # re-apply the theme (the shell owns both; changing the appearance
        # mode re-themes every CTk root and resets its titlebar icon on Windows,
        # which showed up as a spurious root.iconbitmap() call).
        container = parent

    root = ctk.CTkFrame(container, fg_color=BG, corner_radius=0)
    root.pack(fill="both", expand=True, padx=14, pady=12)
    root.grid_columnconfigure(0, weight=1, minsize=430)
    root.grid_columnconfigure(1, weight=1, minsize=430)
    root.grid_rowconfigure(2, weight=1)
    app._root_frame = root

    # ---------------- header ----------------
    head = ctk.CTkFrame(root, fg_color="transparent")
    head.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 10))
    head.grid_columnconfigure(1, weight=1)
    try:
        png = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rvc_icon.png")
        if os.path.isfile(png):
            from PIL import Image

            img = ctk.CTkImage(light_image=Image.open(png), dark_image=Image.open(png), size=(44, 44))
            app._header_icon = img
            ctk.CTkLabel(head, image=img, text="").grid(row=0, column=0, rowspan=2, padx=(0, 10))
    except Exception:  # noqa: BLE001
        pass
    ctk.CTkLabel(head, text="Голос (RVC v2)", text_color=FG,
                 font=ctk.CTkFont(family=_FONT, size=22, weight="bold")).grid(row=0, column=1, sticky="w")
    ctk.CTkLabel(head, text="Микрофон → RVC (Colab T4 или локальная GPU) → виртуальный кабель → игра",
                 text_color=DIM, font=ctk.CTkFont(family=_FONT, size=12)).grid(row=1, column=1, sticky="w")

    mode_box = ctk.CTkFrame(head, fg_color=CARD, corner_radius=12, border_width=1, border_color=BORDER)
    mode_box.grid(row=0, column=2, rowspan=2, sticky="e")
    ctk.CTkLabel(mode_box, text="Где считать голос:", text_color=DIM,
                 font=ctk.CTkFont(size=11)).pack(anchor="w", padx=12, pady=(8, 2))
    app.mode_var = tk.StringVar(value="auto")
    app.mode_seg = ctk.CTkSegmentedButton(
        mode_box, values=["Авто", "Colab T4", "Локально"],
        command=lambda v: app._on_mode_changed(v), variable=app.mode_var)
    app.mode_seg.pack(padx=10, pady=(0, 10))

    # ---------------- start / stop bar ----------------
    bar = ctk.CTkFrame(root, fg_color=CARD, corner_radius=14, border_width=1, border_color=BORDER)
    bar.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 10))
    app.btn_start = ctk.CTkButton(bar, text="▶  Запустить голос", height=44, width=200,
                                  corner_radius=12, fg_color=ACCENT, hover_color=ACCENT_HOVER,
                                  font=ctk.CTkFont(family=_FONT, size=15, weight="bold"),
                                  command=app.start)
    app.btn_start.pack(side="left", padx=(14, 8), pady=10)
    app.btn_stop = ctk.CTkButton(bar, text="■  Остановить", height=44, width=140,
                                 corner_radius=12, fg_color=CARD2, hover_color="#2a2f3a",
                                 text_color=FG, state="disabled", command=app.stop)
    app.btn_stop.pack(side="left", padx=4, pady=10)
    app.status = ctk.CTkLabel(bar, text="Готово к запуску", text_color=DIM,
                              font=ctk.CTkFont(family=_FONT, size=13, weight="bold"))
    app.status.pack(side="left", padx=14)

    # ---------------- left column (scrollable: many editable settings) ----------------
    left = ctk.CTkScrollableFrame(root, fg_color="transparent", width=440,
                                  scrollbar_button_color=BORDER,
                                  scrollbar_button_hover_color="#3a4150")
    left.grid(row=2, column=0, sticky="nsew", padx=(0, 8))
    left.grid_columnconfigure(0, weight=1)
    app._left_frame = left

    # --- voice card
    vsec = Section(left, "ГОЛОС")
    vsec.grid(row=0, column=0, sticky="ew", pady=(0, 10))
    app.voice_var = tk.StringVar(value="")
    app.voice_box = CompatCombo(vsec, values=[], variable=app.voice_var,
                                    state="readonly", height=36,
                                    command=lambda v: app._on_voice_selected())
    vsec.widget(app.voice_box)
    vrow = ctk.CTkFrame(vsec, fg_color="transparent")
    vrow.grid(row=vsec.row(), column=1, sticky="w", padx=(0, 16), pady=(4, 4))
    app.btn_voice_add = ctk.CTkButton(vrow, text="➕ Добавить голос", width=150, height=32,
                                      fg_color=CARD2, hover_color="#2a2f3a", text_color=FG,
                                      command=app.open_add_voice)
    app.btn_voice_add.pack(side="left", padx=(0, 8))
    app.btn_voice_new = ctk.CTkButton(vrow, text="🎙 Создать голос (обучить)", width=200, height=32,
                                      fg_color="#7c3aed", hover_color="#6d28d9", text_color="white",
                                      command=app.open_voice_studio)
    app.btn_voice_new.pack(side="left")
    app.voice_info = ctk.CTkLabel(vsec, text="", text_color=DIM, anchor="w", justify="left",
                                  wraplength=400, font=ctk.CTkFont(size=11))
    app.voice_info.grid(row=vsec.row(), column=0, columnspan=2, sticky="w", padx=16, pady=(0, 12))

    # --- sound card
    ssec = Section(left, "ЗВУК")
    ssec.grid(row=1, column=0, sticky="ew", pady=(0, 10))
    ssec.label("Микрофон")
    mrow = ctk.CTkFrame(ssec, fg_color="transparent")
    mrow.grid(row=ssec._row - 1, column=1, sticky="ew", padx=(0, 16), pady=4)
    mrow.grid_columnconfigure(0, weight=1)
    app.mic_var = tk.StringVar(value="")
    app.mic_box = CompatCombo(mrow, values=[], variable=app.mic_var, height=34,
                              command=lambda v: app._on_mic_or_out_changed())
    app.mic_box.grid(row=0, column=0, sticky="ew")
    ctk.CTkButton(mrow, text="↻", width=36, height=34, fg_color=CARD2, hover_color="#2a2f3a",
                  text_color=FG, command=app.refresh_devices).grid(row=0, column=1, padx=(6, 0))

    ssec.label("Выход в игру")
    app.out_var = tk.StringVar(value="")
    app.out_box = CompatCombo(ssec, values=[], variable=app.out_var, height=34,
                              command=lambda v: app._on_mic_or_out_changed())
    ssec.widget(app.out_box)

    ssec.label("Чувствительность")
    app.sens_var = tk.StringVar(value="низкая")
    app.sens_box = CompatCombo(ssec, values=["низкая", "средняя", "высокая"],
                                   variable=app.sens_var, state="readonly", height=34,
                                   command=lambda v: app._apply_live_settings())
    ssec.widget(app.sens_box)

    ssec.label("Усиление микрофона")
    app.mic_gain_slider = ctk.CTkSlider(ssec, from_=0.0, to=2.5, number_of_steps=25,
                                        command=lambda v: app._on_gain_slider("mic_gain", v))
    ssec.widget(app.mic_gain_slider)
    app.mic_gain_lbl = ctk.CTkLabel(ssec, text="1.00×", text_color=DIM, width=52,
                                    font=ctk.CTkFont(size=11))
    app.mic_gain_lbl.grid(row=ssec._row - 1, column=2, sticky="e", padx=(0, 12), pady=4)

    ssec.label("Громкость голоса (в кабель)")
    app.vol_slider = ctk.CTkSlider(ssec, from_=0.0, to=1.5, number_of_steps=30,
                                   command=lambda v: app._on_gain_slider("out_gain", v))
    ssec.widget(app.vol_slider)
    app.vol_lbl = ctk.CTkLabel(ssec, text="70%", text_color=DIM, width=52,
                               font=ctk.CTkFont(size=11))
    app.vol_lbl.grid(row=ssec._row - 1, column=2, sticky="e", padx=(0, 12), pady=4)

    app.monitor_var = tk.BooleanVar(value=False)
    app.monitor_sw = ctk.CTkSwitch(ssec, text="Слушать себя (наушники; может быть эхо!)",
                                   variable=app.monitor_var, text_color=FG,
                                   progress_color=ACCENT,
                                   command=lambda: app._on_monitor_toggled())
    ssec.widget(app.monitor_sw, sticky="w")

    ssec.label("Подавление фона (шум ПК / вентилятор)")
    app.nr_slider = ctk.CTkSlider(ssec, from_=0.0, to=1.0, number_of_steps=20,
                                  command=lambda v: app._on_gain_slider("nr", v))
    ssec.widget(app.nr_slider)
    app.nr_lbl = ctk.CTkLabel(ssec, text="60%", text_color=DIM, width=52,
                              font=ctk.CTkFont(size=11))
    app.nr_lbl.grid(row=ssec._row - 1, column=2, sticky="e", padx=(0, 12), pady=4)

    app.btn_mictest = ctk.CTkButton(ssec, text="🎤 Проверить микрофон", height=34,
                                    fg_color=CARD2, hover_color="#2a2f3a", text_color=FG,
                                    command=app.mic_test)
    ssec.widget(app.btn_mictest, sticky="w")
    app.mic_level = ctk.CTkLabel(ssec, text="уровень: —", text_color=DIM,
                                 font=ctk.CTkFont(size=11))
    ssec.widget(app.mic_level, sticky="w")

    # --- quality card
    qsec = Section(left, "КАЧЕСТВО ГОЛОСА (RVC v2)")
    qsec.grid(row=2, column=0, sticky="ew")
    qsec.label("Пресет")
    app.preset_var = tk.StringVar(value="Сбалансированный")
    app.preset_box = CompatCombo(qsec, values=["Сбалансированный", "Мягче / естественнее",
                                                   "Ярче тембр", "Свои настройки"],
                                     variable=app.preset_var, state="readonly", height=34,
                                     command=lambda v: app._on_preset(v))
    qsec.widget(app.preset_box)

    qsec.label("Pitch (полутонов)")
    app.pitch_slider = ctk.CTkSlider(qsec, from_=-12, to=24, number_of_steps=72,
                                     command=lambda v: app._on_quality_slider("pitch", v))
    qsec.widget(app.pitch_slider)
    app.pitch_lbl = ctk.CTkLabel(qsec, text="+12", text_color=DIM, width=52)
    app.pitch_lbl.grid(row=qsec._row - 1, column=2, sticky="e", padx=(0, 12), pady=4)

    qsec.label("Index rate (сходство тембра)")
    app.index_slider = ctk.CTkSlider(qsec, from_=0.0, to=1.0, number_of_steps=20,
                                     command=lambda v: app._on_quality_slider("index_rate", v))
    qsec.widget(app.index_slider)
    app.index_lbl = ctk.CTkLabel(qsec, text="1.00", text_color=DIM, width=52)
    app.index_lbl.grid(row=qsec._row - 1, column=2, sticky="e", padx=(0, 12), pady=4)

    qsec.label("Protect (защита согласных)")
    app.protect_slider = ctk.CTkSlider(qsec, from_=0.0, to=0.5, number_of_steps=50,
                                       command=lambda v: app._on_quality_slider("protect", v))
    qsec.widget(app.protect_slider)
    app.protect_lbl = ctk.CTkLabel(qsec, text="0.33", text_color=DIM, width=52)
    app.protect_lbl.grid(row=qsec._row - 1, column=2, sticky="e", padx=(0, 12), pady=4)

    qsec.label("Буфер (задержка), с")
    app.buf_var = tk.StringVar(value="0.8")
    app.buf_slider = ctk.CTkSlider(qsec, from_=0.4, to=1.6, number_of_steps=24,
                                   command=lambda v: app._on_quality_slider("buffer", v))
    qsec.widget(app.buf_slider)
    app.buf_lbl = ctk.CTkLabel(qsec, text="0.80 с", text_color=DIM, width=52)
    app.buf_lbl.grid(row=qsec._row - 1, column=2, sticky="e", padx=(0, 12), pady=4)

    app.autosave_lbl = ctk.CTkLabel(qsec, text="Изменения сохраняются автоматически и применяются на лету",
                                    text_color=DIM, font=ctk.CTkFont(size=11))
    app.autosave_lbl.grid(row=qsec.row(), column=0, columnspan=2, sticky="w", padx=16, pady=(0, 10))
    qsec._row += 1

    # ---------------- right column ----------------
    right = ctk.CTkFrame(root, fg_color="transparent")
    right.grid(row=2, column=1, sticky="nsew", padx=(8, 0))
    right.grid_columnconfigure(0, weight=1)
    right.grid_rowconfigure(2, weight=1)

    # --- accounts card
    asec = Section(right, "COLAB-АККАУНТЫ (мульти-аккаунт)")
    asec.grid(row=0, column=0, sticky="ew", pady=(0, 10))
    app.acc_label = ctk.CTkLabel(asec, text="проверяю…", text_color=FG, anchor="w", justify="left",
                                 wraplength=430, height=0, font=ctk.CTkFont(size=11))
    app.acc_label.grid(row=asec.row(), column=0, columnspan=2, sticky="w", padx=16, pady=4)
    app.btn_add_acc = ctk.CTkButton(asec, text="➕ Добавить Google-аккаунт", height=34,
                                    fg_color=CARD2, hover_color="#2a2f3a", text_color=FG,
                                    command=app.add_account)
    app.btn_add_acc.grid(row=asec.row(), column=0, columnspan=2, sticky="w", padx=16, pady=(4, 12))

    # --- tips card
    tsec = Section(right, "ПОДСКАЗКИ")
    tsec.grid(row=1, column=0, sticky="ew", pady=(0, 10))
    tips = ("• В игре / Discord выбери микрофон виртуального кабеля: Windows — «CABLE Output (VB-Audio Virtual Cable)», "
            "macOS — «BlackHole 2ch», Linux — «VirtualLive_Cable».\n"
            "• Голос НЕ запускается сам: открой вкладку и нажми «▶ Запустить голос».\n"
            "• «Авто» = сначала Colab T4 (перебор аккаунтов), при 503 — локальная GPU.\n"
            "• Если Colab-сессия оборвалась (простой или сеть), голос сам поднимет новую T4 и перезапустит клиент.\n"
            "• Все настройки применяются на лету и сохраняются в voice/settings.json.\n"
            "• Полный лог — в окне ниже и в voice/logs/launcher.log.")
    ctk.CTkLabel(tsec, text=tips, text_color=DIM, justify="left", anchor="w",
                 font=ctk.CTkFont(size=11)).grid(row=1, column=0, columnspan=2, sticky="w",
                                                 padx=16, pady=(0, 12))

    # --- log card
    lsec = Section(right, "ЛОГ")
    lsec.grid(row=2, column=0, sticky="nsew")
    lsec.grid_rowconfigure(1, weight=1)
    app.log = ctk.CTkTextbox(lsec, fg_color="#0a0c10", text_color="#cfd6e2",
                             font=ctk.CTkFont(family=_MONO, size=11),
                             corner_radius=10, wrap="word", border_width=0)
    app.log.grid(row=1, column=0, columnspan=2, sticky="nsew", padx=12, pady=(0, 12))


def set_status(app, text: str, kind: str = "info") -> None:
    color = {"info": DIM, "ok": GOOD, "warn": WARN, "bad": BAD, "run": ACCENT}.get(kind, DIM)
    try:
        app.status.configure(text=text, text_color=color)
    except Exception:  # noqa: BLE001
        pass
