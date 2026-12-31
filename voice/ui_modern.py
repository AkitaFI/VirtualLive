# -*- coding: utf-8 -*-
"""Modern UI for the VirtualLive «Voice» tab (CustomTkinter 6.0, glass theme).

The whole application logic lives in voice_tab.VoiceTab; this module only
builds the tab's widgets inside a parent frame (``build(app, parent=...)``) and
exposes the same public attributes the rest of the tab uses (mic_var, mic_box,
out_var, out_box, buf_var, monitor_var, sens_var, acc_label, btn_add_acc,
voice_var, voice_box, voice_info, btn_voice_add, btn_voice_new, btn_start,
btn_stop, btn_mictest, mic_level, status, log, ...).

``build(app)`` without ``parent`` keeps the legacy standalone behaviour (builds
into the root window and sets its title/geometry); ``build(app, parent=frame)``
is the embeddable path used by VoiceTab: no window-level calls are made.

Sections:
  * header: icon + title + connection mode selector (Auto / Colab T4 / Local)
  * voice: picker + add/train + info
  * sound: mic/out pickers, mic test, sensitivity, mic/output/monitor gain
  * quality: pitch, index rate, protect, buffer + presets (RVC v2 defaults)
  * accounts: Colab accounts list + add
  * log + status bar

Language: English is the default; the shell's language pill calls
``retranslate(app)`` which re-renders every label in place (no rebuild needed).
"""
from __future__ import annotations

import os
import sys
import tkinter as tk

import customtkinter as ctk

# Make the app root importable for ``vl`` when run standalone
# (``python voice/voice_tab.py``); the shell already adds it.
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from vl import i18n, theme  # noqa: E402
from vl.widgets import GlassSegmentedButton as _GlassSeg  # noqa: E402

# Palette aliases (backwards compatible for other modules importing them)
BG = theme.BG
CARD = theme.CARD
CARD2 = theme.CARD_2
BORDER = theme.BORDER
FG = theme.FG
DIM = theme.DIM
ACCENT = theme.ACCENT
ACCENT_HOVER = theme.ACCENT_HOVER
GOOD = theme.GOOD
WARN = theme.WARN
BAD = theme.BAD

# Fonts: Segoe UI on Windows, SF Pro on macOS, DejaVu Sans elsewhere.
_FONT = theme.UI_FONT
_MONO = theme.MONO_FONT


def apply_theme() -> None:
    theme.apply_ctk_theme()


def _f(size: int = 12, weight: str = "normal") -> ctk.CTkFont:
    return ctk.CTkFont(family=_FONT, size=size, weight=weight)


def _mf(size: int = 11) -> ctk.CTkFont:
    return ctk.CTkFont(family=_MONO, size=size)


class CompatCombo(ctk.CTkComboBox):
    """CTkComboBox with the ttk.Combobox index API (current()/index()).

    The launcher and the dialogs were written against ttk.Combobox, which has
    current(i) and index(value); CustomTkinter does not.  This small wrapper
    keeps the old call sites working while giving the modern glass look.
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
    """Rounded glass card with a small uppercase title."""

    def __init__(self, master, title: str, **kw):
        opts = theme.card_kwargs()
        opts.update(kw)
        super().__init__(master, **opts)
        self.grid_columnconfigure(1, weight=1)
        self._title_lbl = ctk.CTkLabel(
            self, text=title, font=_f(11, "bold"), text_color=theme.DIM, anchor="w",
        )
        self._title_lbl.grid(row=0, column=0, columnspan=2, sticky="w",
                             padx=18, pady=(14, 6))
        self._row = 1

    def set_title(self, text: str) -> None:
        try:
            self._title_lbl.configure(text=text)
        except Exception:  # noqa: BLE001
            pass

    def row(self) -> int:
        r = self._row
        self._row += 1
        return r

    def label(self, text: str, row: int | None = None, **kw) -> ctk.CTkLabel:
        r = self.row() if row is None else row
        kw.setdefault("text_color", theme.FG)
        kw.setdefault("anchor", "w")
        kw.setdefault("font", _f(12))
        lbl = ctk.CTkLabel(self, text=text, **kw)
        lbl.grid(row=r, column=0, sticky="w", padx=(18, 8), pady=5)
        return lbl

    def widget(self, w, row: int | None = None, **kw):
        r = self.row() if row is None else row
        w.grid(row=r, column=1, sticky=kw.pop("sticky", "ew"),
               padx=(0, 18), pady=kw.pop("pady", 5), **kw)
        return w


def _tips_text() -> str:
    return i18n.tr(
        "• В игре / Discord выбери микрофон виртуального кабеля: Windows — «CABLE Output (VB-Audio Virtual Cable)», "
        "macOS — «BlackHole 2ch», Linux — «VirtualLive_Cable».\n"
        "• Голос НЕ запускается сам: открой вкладку и нажми «▶ Запустить голос».\n"
        "• «Авто» = сначала Colab T4 (перебор аккаунтов), при 503 — локальная GPU.\n"
        "• Если Colab-сессия оборвалась (простой или сеть), голос сам поднимет новую T4 и перезапустит клиент.\n"
        "• Все настройки применяются на лету и сохраняются в voice/settings.json.\n"
        "• Полный лог — в окне ниже и в voice/logs/launcher.log."
    )


def build(app, parent=None) -> None:
    """Build the voice tab.

    ``app`` is the VoiceTab (or, in legacy standalone mode, a tk root with the
    launcher methods).  With ``parent`` the UI is built inside that frame with
    no window-level configuration (title/geometry/iconbitmap) -- the shell owns
    the window.  Without ``parent`` the old standalone behaviour is kept.
    """
    tr = []  # list of (callable) run to re-render texts on language switch
    app._ui_tr = tr

    def reg(fn):
        tr.append(fn)
        return fn

    if parent is None:
        apply_theme()
        # standalone: build into the root window itself
        if hasattr(app, "title"):
            app.title(i18n.tr("VirtualLive — голос"))
        if hasattr(app, "geometry"):
            app.geometry("1120x860")
        if hasattr(app, "minsize"):
            app.minsize(1000, 740)
        try:
            app.configure(fg_color=theme.BG)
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

    root = ctk.CTkFrame(container, fg_color=theme.BG, corner_radius=0)
    root.pack(fill="both", expand=True, padx=18, pady=14)
    root.grid_columnconfigure(0, weight=1, minsize=430)
    root.grid_columnconfigure(1, weight=1, minsize=430)
    root.grid_rowconfigure(2, weight=1)
    app._root_frame = root

    # ---------------- header ----------------
    head = ctk.CTkFrame(root, fg_color="transparent")
    head.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 12))
    head.grid_columnconfigure(1, weight=1)
    try:
        png = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rvc_icon.png")
        if os.path.isfile(png):
            from PIL import Image

            icon_img = theme.mono_image(Image.open(png))
            img = ctk.CTkImage(light_image=icon_img, dark_image=icon_img, size=(44, 44))
            app._header_icon = img
            ctk.CTkLabel(head, image=img, text="").grid(row=0, column=0, rowspan=2, padx=(0, 12))
    except Exception:  # noqa: BLE001
        pass
    head_title = ctk.CTkLabel(head, text=i18n.tr("Голос (RVC v2)"), text_color=theme.FG,
                              font=_f(24, "bold"))
    head_title.grid(row=0, column=1, sticky="w")
    head_sub = ctk.CTkLabel(head, text=i18n.tr(
        "Микрофон → RVC (Colab T4 или локальная GPU) → виртуальный кабель → игра"),
        text_color=theme.DIM, font=_f(12))
    head_sub.grid(row=1, column=1, sticky="w")
    reg(lambda: head_title.configure(text=i18n.tr("Голос (RVC v2)")))
    reg(lambda: head_sub.configure(text=i18n.tr(
        "Микрофон → RVC (Colab T4 или локальная GPU) → виртуальный кабель → игра")))

    mode_box = ctk.CTkFrame(head, fg_color=theme.CARD, corner_radius=20, border_width=1,
                            border_color=theme.BORDER)
    mode_box.grid(row=0, column=2, rowspan=2, sticky="e")
    mode_lbl = ctk.CTkLabel(mode_box, text=i18n.tr("Где считать голос:"), text_color=theme.DIM,
                            font=_f(11))
    mode_lbl.pack(anchor="w", padx=14, pady=(10, 4))
    reg(lambda: mode_lbl.configure(text=i18n.tr("Где считать голос:")))
    app.mode_var = tk.StringVar(value=i18n.tr("Авто"))
    app.mode_seg = _GlassSeg(
        mode_box,
        values=[i18n.tr("Авто"), "Colab T4", i18n.tr("Локально")],
        command=lambda v: app._on_mode_changed(v), variable=app.mode_var,
        font=_f(12, "bold"),
        **theme.seg_kwargs(height=34, corner_radius=17))
    app.mode_seg.pack(padx=12, pady=(0, 12))

    def _retr_mode():
        cur = app.mode_var.get()
        vals = [i18n.tr("Авто"), "Colab T4", i18n.tr("Локально")]
        try:
            app.mode_seg.configure(values=vals)
        except Exception:  # noqa: BLE001
            return
        new_cur = i18n.translate_text(cur)
        if new_cur in vals:
            try:
                app.mode_seg.set(new_cur)
                app.mode_var.set(new_cur)
            except Exception:  # noqa: BLE001
                pass
    reg(_retr_mode)

    # ---------------- start / stop bar ----------------
    bar = ctk.CTkFrame(root, fg_color=theme.CARD, corner_radius=theme.RADIUS_CARD,
                       border_width=1, border_color=theme.BORDER)
    bar.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 12))
    app.btn_start = ctk.CTkButton(
        bar, text=i18n.tr("▶  Запустить голос"), command=app.start,
        **theme.pill_kwargs(primary=True, height=44, width=210, font=_f(14, "bold")))
    app.btn_start.pack(side="left", padx=(14, 8), pady=10)
    app.btn_stop = ctk.CTkButton(
        bar, text=i18n.tr("■  Остановить"), state="disabled", command=app.stop,
        fg_color=theme.BTN_FILL, hover_color=theme.BTN_HOVER,
        border_width=1, border_color=theme.BORDER, text_color=theme.FG,
        text_color_disabled=theme.DIM_2, corner_radius=22, font=_f(13, "bold"))
    app.btn_stop.pack(side="left", padx=4, pady=10)
    app.status = ctk.CTkLabel(bar, text=i18n.tr("Готово к запуску"), text_color=theme.DIM,
                              font=_f(13, "bold"))
    app.status.pack(side="left", padx=14)
    reg(lambda: app.btn_start.configure(text=i18n.tr("▶  Запустить голос")))
    reg(lambda: app.btn_stop.configure(text=i18n.tr("■  Остановить")))

    # ---------------- left column (scrollable: many editable settings) ----------------
    left = ctk.CTkScrollableFrame(root, fg_color="transparent", width=440,
                                  scrollbar_button_color=theme.SCROLLBAR,
                                  scrollbar_button_hover_color=theme.SCROLLBAR_HOVER)
    left.grid(row=2, column=0, sticky="nsew", padx=(0, 8))
    left.grid_columnconfigure(0, weight=1)
    app._left_frame = left

    # --- voice card
    vsec = Section(left, i18n.tr("ГОЛОС"))
    vsec.grid(row=0, column=0, sticky="ew", pady=(0, 12))
    reg(lambda: vsec.set_title(i18n.tr("ГОЛОС")))
    app.voice_var = tk.StringVar(value="")
    app.voice_box = CompatCombo(vsec, values=[], variable=app.voice_var,
                                state="readonly",
                                command=lambda v: app._on_voice_selected(),
                                font=_f(12), **theme.input_kwargs(height=38, corner_radius=19))
    vsec.widget(app.voice_box)
    vrow = ctk.CTkFrame(vsec, fg_color="transparent")
    vrow.grid(row=vsec.row(), column=1, sticky="w", padx=(0, 18), pady=(6, 6))
    app.btn_voice_add = ctk.CTkButton(vrow, text=i18n.tr("➕ Добавить голос"),
                                      command=app.open_add_voice,
                                      **theme.pill_kwargs(height=36, width=170, font=_f(12, "bold")))
    app.btn_voice_add.pack(side="left", padx=(0, 8))
    app.btn_voice_new = ctk.CTkButton(vrow, text=i18n.tr("🎙 Создать голос (обучить)"), command=app.open_voice_studio,
                                      **theme.pill_kwargs(primary=True, height=36, width=220,
                                                          font=_f(12, "bold")))
    app.btn_voice_new.pack(side="left")
    reg(lambda: app.btn_voice_add.configure(text=i18n.tr("➕ Добавить голос")))
    reg(lambda: app.btn_voice_new.configure(text=i18n.tr("🎙 Создать голос (обучить)")))
    app.voice_info = ctk.CTkLabel(vsec, text="", text_color=theme.DIM, anchor="w",
                                  justify="left", wraplength=400, font=_f(11))
    app.voice_info.grid(row=vsec.row(), column=0, columnspan=2, sticky="w", padx=18, pady=(0, 14))

    # --- sound card
    ssec = Section(left, i18n.tr("ЗВУК"))
    ssec.grid(row=1, column=0, sticky="ew", pady=(0, 12))
    reg(lambda: ssec.set_title(i18n.tr("ЗВУК")))
    lbl = ssec.label(i18n.tr("Микрофон"))
    reg(lambda w=lbl: w.configure(text=i18n.tr("Микрофон")))
    mrow = ctk.CTkFrame(ssec, fg_color="transparent")
    mrow.grid(row=ssec._row - 1, column=1, sticky="ew", padx=(0, 18), pady=5)
    mrow.grid_columnconfigure(0, weight=1)
    app.mic_var = tk.StringVar(value="")
    app.mic_box = CompatCombo(mrow, values=[], variable=app.mic_var,
                              command=lambda v: app._on_mic_or_out_changed(),
                              font=_f(12), **theme.input_kwargs(height=36, corner_radius=18))
    app.mic_box.grid(row=0, column=0, sticky="ew")
    app.btn_refresh_dev = ctk.CTkButton(mrow, text="↻", command=app.refresh_devices,
                                        **theme.pill_kwargs(height=36, width=38, font=_f(13, "bold")))
    app.btn_refresh_dev.grid(row=0, column=1, padx=(6, 0))

    lbl = ssec.label(i18n.tr("Выход в игру"))
    reg(lambda w=lbl: w.configure(text=i18n.tr("Выход в игру")))
    app.out_var = tk.StringVar(value="")
    app.out_box = CompatCombo(ssec, values=[], variable=app.out_var,
                              command=lambda v: app._on_mic_or_out_changed(),
                              font=_f(12), **theme.input_kwargs(height=36, corner_radius=18))
    ssec.widget(app.out_box)

    lbl = ssec.label(i18n.tr("Чувствительность"))
    reg(lambda w=lbl: w.configure(text=i18n.tr("Чувствительность")))
    app.sens_var = tk.StringVar(value=i18n.tr("низкая"))
    app.sens_box = CompatCombo(
        ssec, values=[i18n.tr("низкая"), i18n.tr("средняя"), i18n.tr("высокая")],
        variable=app.sens_var, state="readonly",
        command=lambda v: app._apply_live_settings(),
        font=_f(12), **theme.input_kwargs(height=36, corner_radius=18))
    ssec.widget(app.sens_box)

    def _retr_sens():
        cur = app.sens_var.get()
        vals = [i18n.tr("низкая"), i18n.tr("средняя"), i18n.tr("высокая")]
        try:
            app.sens_box.configure(values=vals)
        except Exception:  # noqa: BLE001
            return
        new_cur = i18n.translate_text(cur)
        if new_cur in vals:
            app.sens_box.set(new_cur)
    reg(_retr_sens)

    lbl = ssec.label(i18n.tr("Усиление микрофона"))
    reg(lambda w=lbl: w.configure(text=i18n.tr("Усиление микрофона")))
    app.mic_gain_slider = ctk.CTkSlider(ssec, from_=0.0, to=2.5, number_of_steps=25,
                                        command=lambda v: app._on_gain_slider("mic_gain", v),
                                        **theme.slider_kwargs())
    ssec.widget(app.mic_gain_slider)
    app.mic_gain_lbl = ctk.CTkLabel(ssec, text="1.00×", text_color=theme.DIM, width=56,
                                    font=_f(11))
    app.mic_gain_lbl.grid(row=ssec._row - 1, column=2, sticky="e", padx=(0, 14), pady=5)

    lbl = ssec.label(i18n.tr("Громкость голоса (в кабель)"))
    reg(lambda w=lbl: w.configure(text=i18n.tr("Громкость голоса (в кабель)")))
    app.vol_slider = ctk.CTkSlider(ssec, from_=0.0, to=1.5, number_of_steps=30,
                                   command=lambda v: app._on_gain_slider("out_gain", v),
                                   **theme.slider_kwargs())
    ssec.widget(app.vol_slider)
    app.vol_lbl = ctk.CTkLabel(ssec, text="70%", text_color=theme.DIM, width=56,
                               font=_f(11))
    app.vol_lbl.grid(row=ssec._row - 1, column=2, sticky="e", padx=(0, 14), pady=5)

    app.monitor_var = tk.BooleanVar(value=False)
    app.monitor_sw = ctk.CTkSwitch(
        ssec, text=i18n.tr("Слушать себя (наушники; может быть эхо!)"),
        variable=app.monitor_var, command=lambda: app._on_monitor_toggled(),
        font=_f(12), **theme.switch_kwargs())
    ssec.widget(app.monitor_sw, sticky="w", pady=(8, 4))
    reg(lambda: app.monitor_sw.configure(text=i18n.tr("Слушать себя (наушники; может быть эхо!)")))

    lbl = ssec.label(i18n.tr("Подавление фона (шум ПК / вентилятор)"))
    reg(lambda w=lbl: w.configure(text=i18n.tr("Подавление фона (шум ПК / вентилятор)")))
    app.nr_slider = ctk.CTkSlider(ssec, from_=0.0, to=1.0, number_of_steps=20,
                                  command=lambda v: app._on_gain_slider("nr", v),
                                  **theme.slider_kwargs())
    ssec.widget(app.nr_slider)
    app.nr_lbl = ctk.CTkLabel(ssec, text="60%", text_color=theme.DIM, width=56,
                              font=_f(11))
    app.nr_lbl.grid(row=ssec._row - 1, column=2, sticky="e", padx=(0, 14), pady=5)

    app.btn_mictest = ctk.CTkButton(ssec, text=i18n.tr("🎤 Проверить микрофон"), command=app.mic_test,
                                    **theme.pill_kwargs(height=38, width=240, font=_f(12, "bold")))
    ssec.widget(app.btn_mictest, sticky="w", pady=(8, 4))
    reg(lambda: app.btn_mictest.configure(text=i18n.tr("🎤 Проверить микрофон")))
    app.mic_level = ctk.CTkLabel(ssec, text=i18n.tr("уровень: —"), text_color=theme.DIM,
                                 font=_f(11))
    ssec.widget(app.mic_level, sticky="w", pady=(0, 8))

    # --- quality card
    qsec = Section(left, i18n.tr("КАЧЕСТВО ГОЛОСА (RVC v2)"))
    qsec.grid(row=2, column=0, sticky="ew", pady=(0, 4))
    reg(lambda: qsec.set_title(i18n.tr("КАЧЕСТВО ГОЛОСА (RVC v2)")))
    lbl = qsec.label(i18n.tr("Пресет"))
    reg(lambda w=lbl: w.configure(text=i18n.tr("Пресет")))
    app.preset_var = tk.StringVar(value=i18n.tr("Сбалансированный"))
    app.preset_box = CompatCombo(
        qsec,
        values=[i18n.tr("Сбалансированный"), i18n.tr("Мягче / естественнее"),
                i18n.tr("Ярче тембр"), i18n.tr("Свои настройки")],
        variable=app.preset_var, state="readonly",
        command=lambda v: app._on_preset(v),
        font=_f(12), **theme.input_kwargs(height=36, corner_radius=18))
    qsec.widget(app.preset_box)

    def _retr_preset():
        cur = app.preset_var.get()
        vals = [i18n.tr("Сбалансированный"), i18n.tr("Мягче / естественнее"),
                i18n.tr("Ярче тембр"), i18n.tr("Свои настройки")]
        try:
            app.preset_box.configure(values=vals)
        except Exception:  # noqa: BLE001
            return
        new_cur = i18n.translate_text(cur)
        if new_cur in vals:
            app.preset_box.set(new_cur)
    reg(_retr_preset)

    lbl = qsec.label(i18n.tr("Pitch (полутонов)"))
    reg(lambda w=lbl: w.configure(text=i18n.tr("Pitch (полутонов)")))
    app.pitch_slider = ctk.CTkSlider(qsec, from_=-12, to=24, number_of_steps=72,
                                     command=lambda v: app._on_quality_slider("pitch", v),
                                     **theme.slider_kwargs())
    qsec.widget(app.pitch_slider)
    app.pitch_lbl = ctk.CTkLabel(qsec, text="+12", text_color=theme.DIM, width=56,
                                 font=_f(11))
    app.pitch_lbl.grid(row=qsec._row - 1, column=2, sticky="e", padx=(0, 14), pady=5)

    lbl = qsec.label(i18n.tr("Index rate (сходство тембра)"))
    reg(lambda w=lbl: w.configure(text=i18n.tr("Index rate (сходство тембра)")))
    app.index_slider = ctk.CTkSlider(qsec, from_=0.0, to=1.0, number_of_steps=20,
                                     command=lambda v: app._on_quality_slider("index_rate", v),
                                     **theme.slider_kwargs())
    qsec.widget(app.index_slider)
    app.index_lbl = ctk.CTkLabel(qsec, text="1.00", text_color=theme.DIM, width=56,
                                 font=_f(11))
    app.index_lbl.grid(row=qsec._row - 1, column=2, sticky="e", padx=(0, 14), pady=5)

    lbl = qsec.label(i18n.tr("Protect (защита согласных)"))
    reg(lambda w=lbl: w.configure(text=i18n.tr("Protect (защита согласных)")))
    app.protect_slider = ctk.CTkSlider(qsec, from_=0.0, to=0.5, number_of_steps=50,
                                       command=lambda v: app._on_quality_slider("protect", v),
                                       **theme.slider_kwargs())
    qsec.widget(app.protect_slider)
    app.protect_lbl = ctk.CTkLabel(qsec, text="0.33", text_color=theme.DIM, width=56,
                                   font=_f(11))
    app.protect_lbl.grid(row=qsec._row - 1, column=2, sticky="e", padx=(0, 14), pady=5)

    lbl = qsec.label(i18n.tr("Буфер (задержка), с"))
    reg(lambda w=lbl: w.configure(text=i18n.tr("Буфер (задержка), с")))
    app.buf_var = tk.StringVar(value="0.8")
    app.buf_slider = ctk.CTkSlider(qsec, from_=0.4, to=1.6, number_of_steps=24,
                                   command=lambda v: app._on_quality_slider("buffer", v),
                                   **theme.slider_kwargs())
    qsec.widget(app.buf_slider)
    app.buf_lbl = ctk.CTkLabel(qsec, text=i18n.tr("%.2f с") % 0.8, text_color=theme.DIM,
                               width=56, font=_f(11))
    app.buf_lbl.grid(row=qsec._row - 1, column=2, sticky="e", padx=(0, 14), pady=5)

    app.autosave_lbl = ctk.CTkLabel(
        qsec, text=i18n.tr("Изменения сохраняются автоматически и применяются на лету"),
        text_color=theme.DIM, font=_f(11))
    app.autosave_lbl.grid(row=qsec.row(), column=0, columnspan=2, sticky="w", padx=18,
                          pady=(0, 12))
    qsec._row += 1
    reg(lambda: app.autosave_lbl.configure(
        text=i18n.tr("Изменения сохраняются автоматически и применяются на лету")))

    # ---------------- right column ----------------
    right = ctk.CTkFrame(root, fg_color="transparent")
    right.grid(row=2, column=1, sticky="nsew", padx=(8, 0))
    right.grid_columnconfigure(0, weight=1)
    right.grid_rowconfigure(2, weight=1)

    # --- accounts card
    asec = Section(right, i18n.tr("COLAB-АККАУНТЫ (мульти-аккаунт)"))
    asec.grid(row=0, column=0, sticky="ew", pady=(0, 12))
    reg(lambda: asec.set_title(i18n.tr("COLAB-АККАУНТЫ (мульти-аккаунт)")))
    app.acc_label = ctk.CTkLabel(asec, text=i18n.tr("проверяю…"), text_color=theme.FG,
                                 anchor="w", justify="left", wraplength=430, height=0,
                                 font=_f(11))
    app.acc_label.grid(row=asec.row(), column=0, columnspan=2, sticky="w", padx=18, pady=5)
    app.btn_add_acc = ctk.CTkButton(
        asec, text=i18n.tr("➕ Добавить Google-аккаунт"), command=app.add_account,
        **theme.pill_kwargs(height=36, width=260, font=_f(12, "bold")))
    app.btn_add_acc.grid(row=asec.row(), column=0, columnspan=2, sticky="w", padx=18,
                         pady=(6, 14))
    reg(lambda: app.btn_add_acc.configure(text=i18n.tr("➕ Добавить Google-аккаунт")))

    # --- tips card
    tsec = Section(right, i18n.tr("ПОДСКАЗКИ"))
    tsec.grid(row=1, column=0, sticky="ew", pady=(0, 12))
    reg(lambda: tsec.set_title(i18n.tr("ПОДСКАЗКИ")))
    app._tips_lbl = ctk.CTkLabel(tsec, text=_tips_text(), text_color=theme.DIM, justify="left",
                                 anchor="w", font=_f(11))
    app._tips_lbl.grid(row=1, column=0, columnspan=2, sticky="w", padx=18, pady=(0, 14))
    reg(lambda: app._tips_lbl.configure(text=_tips_text()))

    # --- log card
    lsec = Section(right, i18n.tr("ЛОГ"))
    lsec.grid(row=2, column=0, sticky="nsew")
    lsec.grid_rowconfigure(1, weight=1)
    reg(lambda: lsec.set_title(i18n.tr("ЛОГ")))
    app.log = ctk.CTkTextbox(lsec, fg_color=theme.TEXTBOX_BG, text_color=theme.TEXTBOX_FG,
                             font=_mf(11), corner_radius=14, wrap="word", border_width=1,
                             border_color=theme.BORDER_SOFT)
    app.log.grid(row=1, column=0, columnspan=2, sticky="nsew", padx=14, pady=(0, 14))


def retranslate(app) -> None:
    """Re-render all static texts of the voice tab after a language switch."""
    for fn in list(getattr(app, "_ui_tr", []) or []):
        try:
            fn()
        except Exception:  # noqa: BLE001
            pass
    # dynamic pieces owned by VoiceTab
    for name in ("_update_quality_labels", "_update_voice_info", "refresh_voices"):
        fn = getattr(app, name, None)
        if callable(fn):
            try:
                fn()
            except Exception:  # noqa: BLE001
                pass
    # re-translate the current status line: explicit (ru, en) pair when
    # available, otherwise translate the label text in either direction.
    pair = getattr(app, "_status_pair", None)
    try:
        if pair:
            set_status(app, pair[0] if i18n.is_ru() else pair[1], getattr(app, "_status_kind", "info"))
        else:
            cur = str(app.status.cget("text") or "")
            new = i18n.translate_text(cur)
            if new and new != cur:
                ui_modern_apply = _apply_status
                ui_modern_apply(app, new, getattr(app, "_status_kind", "info"), None)
    except Exception:  # noqa: BLE001
        pass


def set_status(app, text: str, kind: str = "info") -> None:
    """Set the status line and remember (ru, en) pair for language switches.

    ``text`` is translated best-effort via :func:`i18n.auto` unless the caller
    already localised it.  Use :func:`set_status_pair` for dynamic messages so
    the RU and EN variants are both kept.
    """
    pair = getattr(app, "_status_pair", None)
    if pair and text in pair:
        ui = text
        other = pair[1] if text == pair[0] else pair[0]
        pair2 = (text, other)
    else:
        ui = i18n.auto(text)
        pair2 = (text, ui) if i18n.is_en() else (ui, text)
    app._status_pair = pair2
    app._status_kind = kind
    _apply_status(app, ui, kind, pair2)


def _mark_dynamic(app) -> None:
    """Flag that the current status line is not a known RU/EN pair."""
    app._status_pair = None


def set_status_pair(app, ru: str, en: str, kind: str = "info") -> None:
    """Set a status line that has explicit RU and EN variants (live switchable)."""
    app._status_pair = (ru, en)
    app._status_kind = kind
    _apply_status(app, ru if i18n.is_ru() else en, kind, (ru, en))


def _apply_status(app, text: str, kind: str, pair=None) -> None:
    color = {"info": theme.DIM, "ok": theme.GOOD, "warn": theme.WARN,
             "bad": theme.BAD, "run": theme.FG}.get(kind, theme.DIM)
    try:
        app.status.configure(text=text, text_color=color)
    except Exception:  # noqa: BLE001
        pass
