# -*- coding: utf-8 -*-
"""VirtualLive «Install» tab.

Everything the app needs is installed from here without leaving the window:
the virtual audio cable (VB-Cable / BlackHole / PipeWire), base voice models,
face-swap models, voices and the user's own Google account for Colab.

The build ships no keys, accounts, voices or models — they are downloaded on
demand from official sources / the project's GitHub Releases.

UI: monochrome iOS-26 glass cards + pill buttons, English/Russian live switch,
smooth animated progress with percent, speed and time remaining.
"""
from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
import time
import traceback
from tkinter import filedialog, messagebox, simpledialog
from typing import Callable, Optional

import customtkinter as ctk

from . import catalog, drivers, i18n, installer, paths, plat, theme, widgets

# Palette aliases (backwards compatible)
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
VIOLET = theme.VIOLET

FONT = theme.UI_FONT


def _font(size: int = 12, weight: str = "normal", mono: bool = False) -> ctk.CTkFont:
    return ctk.CTkFont(family=theme.MONO_FONT if mono else FONT, size=size, weight=weight)


class InstallTab(ctk.CTkFrame):
    """Install tab embedded into the VirtualLive window (vl/shell.py)."""

    def __init__(self, master, *, on_add_account: Optional[Callable[[], None]] = None,
                 on_voices_changed: Optional[Callable[[], None]] = None,
                 switch_cb: Optional[Callable[[str], None]] = None):
        super().__init__(master, fg_color=theme.BG, corner_radius=0)
        self.on_add_account = on_add_account
        self.on_voices_changed = on_voices_changed
        self.switch_cb = switch_cb
        self._q: "queue.Queue[tuple]" = queue.Queue()
        self._busy = False
        self._cancel = threading.Event()
        self._state: dict = {}
        self._last_report: dict = {}
        self._accounts: dict = {}
        self._tr: list = []          # retranslation callbacks (static texts)
        self._cable_installed = False
        self._voices_count = 0
        self._status_state: tuple = ("key", "install.ready_hint", {})
        self._status_color = theme.FG_SOFT
        self._prog = {
            "active": False, "done": 0, "total": None, "t0": 0.0,
            "samples": [], "rate": 0.0, "phase": "", "title": "",
        }
        self._spinner = None
        self._build()
        self._spinner = widgets.Spinner(self.work_lbl, text_fn=self._spin_text)
        self.after(100, self._poll)
        self.after(150, self.refresh)

    # ------------------------------------------------------------------ helpers
    def _reg(self, fn):
        self._tr.append(fn)
        return fn

    def _label(self, parent, key: str, **kw) -> ctk.CTkLabel:
        kw.setdefault("text_color", theme.FG)
        lbl = ctk.CTkLabel(parent, text=i18n.t(key), **kw)
        self._reg(lambda w=lbl, k=key: w.configure(text=i18n.t(k)))
        return lbl

    def _button(self, parent, key: str, command, *, primary: bool = False,
                height: int = theme.BTN_HEIGHT, width: Optional[int] = None,
                font_size: int = 12, **kw) -> widgets.PillButton:
        opts = theme.pill_kwargs(primary=primary, height=height,
                                 font=_font(font_size, "bold" if primary else "normal"))
        if width is not None:
            opts["width"] = width
        opts.update(kw)
        btn = widgets.PillButton(parent, text=i18n.t(key), command=command, **opts)
        self._reg(lambda w=btn, k=key: w.configure(text=i18n.t(k)))
        return btn

    def _spin_text(self, i: int) -> str:
        frame = widgets.Spinner.FRAMES[i % len(widgets.Spinner.FRAMES)]
        return "%s  %s" % (frame, i18n.t("install.working"))

    # ------------------------------------------------------------------ UI
    def _build(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=1)

        scroll = ctk.CTkScrollableFrame(self, fg_color=theme.BG, corner_radius=0,
                                        scrollbar_button_color=theme.SCROLLBAR,
                                        scrollbar_button_hover_color=theme.SCROLLBAR_HOVER)
        scroll.grid(row=0, column=0, sticky="nsew", padx=(4, 4), pady=(0, 0))
        scroll.grid_columnconfigure(0, weight=1)
        self._scroll = scroll

        # ---------------- header ----------------
        head = ctk.CTkFrame(scroll, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", padx=26, pady=(18, 12))
        head.grid_columnconfigure(0, weight=1)
        self._label(head, "install.title", text_color=theme.FG,
                    font=_font(26, "bold"), anchor="w").grid(row=0, column=0, sticky="w")
        self._label(head, "install.subtitle", text_color=theme.DIM, font=_font(12),
                    justify="left", anchor="w", wraplength=860).grid(
            row=1, column=0, sticky="w", pady=(4, 0))
        self.summary_lbl = ctk.CTkLabel(head, text=i18n.t("install.checking_env"),
                                        text_color=theme.DIM, font=_font(12, "bold"),
                                        anchor="e", fg_color=theme.CARD, corner_radius=18,
                                        padx=14, pady=7)
        self.summary_lbl.grid(row=0, column=1, rowspan=2, sticky="e", padx=(16, 0))

        # ---------------- progress glass bar ----------------
        bar = ctk.CTkFrame(scroll, **theme.card_kwargs(corner_radius=20))
        bar.grid(row=1, column=0, sticky="ew", padx=26, pady=(0, 14))
        bar.grid_columnconfigure(0, weight=1)
        self.status_lbl = ctk.CTkLabel(bar, text=i18n.t("install.ready_hint"),
                                       text_color=theme.FG, font=_font(12, "bold"), anchor="w")
        self.status_lbl.grid(row=0, column=0, sticky="w", padx=18, pady=(12, 2))
        self.work_lbl = ctk.CTkLabel(bar, text="", text_color=theme.DIM, font=_font(11),
                                     anchor="e")
        self.work_lbl.grid(row=0, column=1, sticky="e", padx=18, pady=(12, 2))
        self.work_lbl.grid_remove()

        self.progress = widgets.GlassProgressBar(bar, height=12)
        self.progress.set(0, animate=False)
        self.progress.grid(row=1, column=0, columnspan=2, sticky="ew", padx=18, pady=(6, 4))

        prow = ctk.CTkFrame(bar, fg_color="transparent")
        prow.grid(row=2, column=0, columnspan=2, sticky="ew", padx=18, pady=(0, 12))
        prow.grid_columnconfigure(0, weight=1)
        self.progress_lbl = ctk.CTkLabel(prow, text="", text_color=theme.DIM,
                                         font=_font(11), anchor="w")
        self.progress_lbl.grid(row=0, column=0, sticky="w")
        self.btn_cancel = widgets.PillButton(
            prow, text=i18n.t("install.cancel"), width=110, height=30,
            corner_radius=15, border_width=1, fg_color="transparent",
            hover_color=theme.BTN_GHOST_HOVER, border_color=theme.BORDER,
            text_color=theme.DIM, font=_font(11), state="disabled",
            command=self._on_cancel_click)
        self.btn_cancel.grid(row=0, column=1, sticky="e")
        self._reg(lambda: self.btn_cancel.configure(text=i18n.t("install.cancel")))
        self._progress_row = 1

        # ---------------- cards ----------------
        self._env_card = self._make_card(scroll, 2, "install.step1", "install.step1.sub")
        self._drv_card = self._make_card(scroll, 3, "install.step2", "install.step2.sub")
        self._mdl_card = self._make_card(scroll, 4, "install.step3", "install.step3.sub")
        self._voice_card = self._make_card(scroll, 5, "install.step4", "install.step4.sub")
        self._acc_card = self._make_card(scroll, 6, "install.step5", "install.step5.sub")
        self._about_card = self._make_card(scroll, 8, "install.about", "")

        # env card: rows are rebuilt on refresh
        self.env_box = ctk.CTkFrame(self._env_card, fg_color="transparent")
        self.env_box.grid(row=1, column=0, sticky="ew", padx=18, pady=(2, 6))
        self.env_box.grid_columnconfigure(0, weight=1)
        self.btn_refresh = self._button(self._env_card, "install.refresh_check", self.refresh,
                                        primary=False, height=36, width=210)
        self.btn_refresh.grid(row=2, column=0, sticky="w", padx=18, pady=(4, 14))

        # driver card
        self.drv_title = ctk.CTkLabel(self._drv_card, text="", text_color=theme.FG,
                                      font=_font(14, "bold"), anchor="w", justify="left")
        self.drv_title.grid(row=1, column=0, sticky="w", padx=18, pady=(0, 2))
        self.drv_desc = ctk.CTkLabel(self._drv_card, text="", text_color=theme.DIM,
                                     font=_font(11), justify="left", anchor="w",
                                     wraplength=880)
        self.drv_desc.grid(row=2, column=0, sticky="w", padx=18, pady=(0, 8))
        drow = ctk.CTkFrame(self._drv_card, fg_color="transparent")
        drow.grid(row=3, column=0, sticky="w", padx=18, pady=(0, 14))
        self.btn_driver = widgets.PillButton(drow, text="", command=self.install_driver,
                                             **theme.pill_kwargs(primary=True, height=38,
                                                                 width=280, font=_font(12, "bold")))
        self.btn_driver.pack(side="left")
        self.drv_state = ctk.CTkLabel(drow, text=i18n.t("install.checking"), text_color=theme.DIM,
                                      font=_font(11))
        self.drv_state.pack(side="left", padx=(14, 0))

        # models card
        mrow = ctk.CTkFrame(self._mdl_card, fg_color="transparent")
        mrow.grid(row=1, column=0, sticky="ew", padx=18, pady=(2, 14))
        mrow.grid_columnconfigure(0, weight=1)
        self.btn_base = widgets.PillButton(mrow, text="", command=self.install_base_models,
                                           **theme.pill_kwargs(height=38, width=340))
        self.btn_base.grid(row=0, column=0, sticky="w", pady=(0, 6))
        self.base_state = ctk.CTkLabel(mrow, text=i18n.t("install.checking"), text_color=theme.DIM,
                                       font=_font(11), anchor="w", justify="left")
        self.base_state.grid(row=1, column=0, sticky="w", pady=(0, 12))

        frow = ctk.CTkFrame(mrow, fg_color="transparent")
        frow.grid(row=2, column=0, sticky="ew")
        frow.grid_columnconfigure(0, weight=1)
        self.btn_fs = widgets.PillButton(frow, text="", command=self.install_fs_models,
                                         **theme.pill_kwargs(height=38, width=340))
        self.btn_fs.grid(row=0, column=0, sticky="w")
        self.enh_var = ctk.BooleanVar(value=True)
        self.enh_sw = ctk.CTkSwitch(frow, text=i18n.t("install.enhancer"),
                                    variable=self.enh_var, font=_font(11),
                                    **theme.switch_kwargs(text_color=theme.DIM))
        self.enh_sw.grid(row=1, column=0, sticky="w", pady=(8, 0))
        self._reg(lambda: self.enh_sw.configure(text=i18n.t("install.enhancer")))
        self.fs_state = ctk.CTkLabel(mrow, text=i18n.t("install.checking"), text_color=theme.DIM,
                                     font=_font(11), anchor="w", justify="left")
        self.fs_state.grid(row=3, column=0, sticky="w", pady=(8, 0))
        self.btn_fs_all = self._button(mrow, "install.download_all", self.install_everything,
                                       primary=True, height=40, width=340)
        self.btn_fs_all.grid(row=4, column=0, sticky="w", pady=(14, 0))

        # voices card
        vrow = ctk.CTkFrame(self._voice_card, fg_color="transparent")
        vrow.grid(row=1, column=0, sticky="ew", padx=18, pady=(2, 12))
        vrow.grid_columnconfigure(0, weight=1)
        self.voices_lbl = ctk.CTkLabel(vrow, text=i18n.t("install.checking"), text_color=theme.FG,
                                       font=_font(12), anchor="w", justify="left",
                                       wraplength=860)
        self.voices_lbl.grid(row=0, column=0, sticky="w", pady=(0, 8))
        self.catalog_box = ctk.CTkFrame(vrow, fg_color="transparent")
        self.catalog_box.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        self.catalog_box.grid_columnconfigure(0, weight=1)
        btns = ctk.CTkFrame(vrow, fg_color="transparent")
        btns.grid(row=2, column=0, sticky="w", pady=(6, 0))
        self._button(btns, "install.voice_from_file", self.add_voice_file,
                     height=36, width=330).pack(side="left")
        self._button(btns, "install.voice_by_url", self.add_voice_url,
                     height=36, width=210).pack(side="left", padx=(10, 0))
        self._button(btns, "install.voice_create", lambda: self._switch("voice"),
                     height=36, width=220).pack(side="left", padx=(10, 0))
        self.voice_hint = self._label(vrow, "install.voice_hint", text_color=theme.DIM,
                                      font=_font(11), anchor="w", justify="left",
                                      wraplength=860)
        self.voice_hint.grid(row=3, column=0, sticky="w", pady=(10, 0))

        # accounts card
        arow = ctk.CTkFrame(self._acc_card, fg_color="transparent")
        arow.grid(row=1, column=0, sticky="ew", padx=18, pady=(2, 14))
        arow.grid_columnconfigure(0, weight=1)
        self._label(arow, "install.accounts_note", text_color=theme.DIM, font=_font(11),
                    justify="left", anchor="w", wraplength=860).grid(
            row=0, column=0, sticky="w", pady=(0, 8))
        self.accounts_lbl = ctk.CTkLabel(arow, text=i18n.t("install.checking"), text_color=theme.FG,
                                         font=_font(12), anchor="w", justify="left",
                                         wraplength=860)
        self.accounts_lbl.grid(row=1, column=0, sticky="w", pady=(0, 10))
        abtns = ctk.CTkFrame(arow, fg_color="transparent")
        abtns.grid(row=2, column=0, sticky="w")
        self.btn_add_acc = self._button(abtns, "install.sign_in_google", self.add_account,
                                        primary=True, height=38, width=250)
        self.btn_add_acc.pack(side="left")
        self._button(abtns, "install.refresh_list", self.refresh_accounts,
                     height=38, width=190).pack(side="left", padx=(10, 0))
        self.btn_colab = self._button(abtns, "install.open_colab",
                                      lambda: plat.open_url("https://colab.research.google.com/"),
                                      height=38, width=220)
        self.btn_colab.pack(side="left", padx=(10, 0))

        # about card
        self.about_lbl = ctk.CTkLabel(
            self._about_card,
            text=i18n.t("install.about_text", version=paths.APP_VERSION, url=paths.APP_URL),
            text_color=theme.DIM, font=_font(11), justify="left", anchor="w", wraplength=860)
        self.about_lbl.grid(row=1, column=0, sticky="w", padx=18, pady=(2, 8))
        self._reg(lambda: self.about_lbl.configure(
            text=i18n.t("install.about_text", version=paths.APP_VERSION, url=paths.APP_URL)))
        arow2 = ctk.CTkFrame(self._about_card, fg_color="transparent")
        arow2.grid(row=2, column=0, sticky="w", padx=18, pady=(0, 14))
        for key, cmd in (
            ("install.open_app_dir", lambda: self._open_dir(paths.ROOT)),
            ("install.open_voices_dir", lambda: self._open_dir(paths.VOICES_DIR)),
            ("install.open_models_dir", lambda: self._open_dir(paths.FS_MODELS_DIR)),
            ("install.open_logs", lambda: self._open_dir(paths.LOGS_DIR)),
            ("shell.github", lambda: plat.open_url(paths.APP_URL)),
        ):
            self._button(arow2, key, cmd, height=34, font_size=11).pack(side="left", padx=(0, 8))

        # log
        log_card = ctk.CTkFrame(scroll, **theme.card_kwargs())
        log_card.grid(row=9, column=0, sticky="ew", padx=26, pady=(0, 22))
        log_card.grid_columnconfigure(0, weight=1)
        self._label(log_card, "install.install_log", text_color=theme.DIM,
                    font=_font(11, "bold")).grid(row=0, column=0, sticky="w", padx=18, pady=(12, 6))
        self.log = ctk.CTkTextbox(log_card, fg_color=theme.TEXTBOX_BG, text_color=theme.TEXTBOX_FG,
                                  font=_font(11, mono=True), corner_radius=14,
                                  wrap="word", border_width=1, border_color=theme.BORDER_SOFT,
                                  height=180)
        self.log.grid(row=1, column=0, sticky="ew", padx=16, pady=(0, 16))
        self.log.configure(state="disabled")

        # initial dynamic texts
        self._refresh_driver_texts()

    def _make_card(self, parent, row: int, title_key: str, subtitle_key: str = "") -> ctk.CTkFrame:
        card = ctk.CTkFrame(parent, **theme.card_kwargs())
        card.grid(row=row, column=0, sticky="ew", padx=26, pady=(0, 14))
        card.grid_columnconfigure(0, weight=1)
        head = ctk.CTkFrame(card, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", padx=18, pady=(14, 4))
        head.grid_columnconfigure(0, weight=1)
        self._label(head, title_key, text_color=theme.FG, font=_font(12, "bold"),
                    anchor="w").grid(row=0, column=0, sticky="w")
        if subtitle_key:
            self._label(head, subtitle_key, text_color=theme.DIM, font=_font(11),
                        anchor="w").grid(row=1, column=0, sticky="w", pady=(2, 0))
        return card

    # ---------------------------------------------------------------- language
    def retranslate(self) -> None:
        """Re-render every text after a live language switch."""
        try:
            for fn in list(self._tr):
                try:
                    fn()
                except Exception:  # noqa: BLE001
                    pass
            self._refresh_driver_texts()
            if self._last_report:
                self._apply_report(self._last_report)
            else:
                self.summary_lbl.configure(text=i18n.t("install.checking_env"))
                self._set_env_rows_placeholder()
            self._apply_accounts(self._accounts)
            self._rebuild_catalog()
            self._apply_status_state()
            if self._busy:
                self._render_progress()
            else:
                self.work_lbl.grid_remove()
        except Exception:  # noqa: BLE001
            pass

    def _set_env_rows_placeholder(self) -> None:
        for w in self.env_box.winfo_children():
            try:
                w.destroy()
            except Exception:  # noqa: BLE001
                pass
        ctk.CTkLabel(self.env_box, text=i18n.t("install.checking"), text_color=theme.DIM,
                     font=_font(11), anchor="w").grid(row=0, column=0, sticky="w", pady=4)

    # ---------------------------------------------------------------- drivers text
    def _driver_title_key(self) -> str:
        if plat.IS_WIN:
            return "install.drv.title_win"
        if plat.IS_MAC:
            return "install.drv.title_mac"
        return "install.drv.title_linux"

    def _driver_desc_key(self) -> str:
        if plat.IS_WIN:
            return "install.drv.desc_win"
        if plat.IS_MAC:
            return "install.drv.desc_mac"
        return "install.drv.desc_linux"

    def _driver_btn_key(self) -> str:
        if plat.IS_WIN:
            return "install.drv.btn_win"
        if plat.IS_MAC:
            return "install.drv.btn_mac"
        return "install.drv.btn_linux"

    def _refresh_driver_texts(self) -> None:
        try:
            self.drv_title.configure(text=i18n.t(self._driver_title_key()))
            self.drv_desc.configure(text=i18n.t(self._driver_desc_key()))
            if self._cable_installed:
                self.btn_driver.configure(text=i18n.t("install.drv.btn_done"))
            else:
                self.btn_driver.configure(text=i18n.t(self._driver_btn_key()))
        except Exception:  # noqa: BLE001
            pass

    # ---------------------------------------------------------------- helpers
    def _open_dir(self, path: str) -> None:
        try:
            os.makedirs(path, exist_ok=True)
            plat.open_path(path)
        except Exception as exc:  # noqa: BLE001
            self._set_status(i18n.t("install.open_dir_failed", exc), BAD)

    def _switch(self, name: str) -> None:
        if self.switch_cb:
            try:
                self.switch_cb(name)
            except Exception:  # noqa: BLE001
                pass

    # ---------------------------------------------------------------- queue
    def _q_put(self, kind: str, payload=None) -> None:
        self._q.put((kind, payload))

    def _poll(self) -> None:
        try:
            while True:
                kind, payload = self._q.get_nowait()
                if kind == "log":
                    self._append_log(payload)
                elif kind == "progress":
                    self._on_progress(payload)
                elif kind == "status":
                    text, color = payload
                    self._set_status(text, color)
                elif kind == "report":
                    self._apply_report(payload)
                elif kind == "done":
                    self._on_task_done(payload)
        except queue.Empty:
            pass
        if not getattr(self, "_shutdown_done", False):
            try:
                self.after(100, self._poll)
            except Exception:  # noqa: BLE001
                pass

    def _append_log(self, msg: str) -> None:
        try:
            self.log.configure(state="normal")
            self.log.insert("end", time.strftime("[%H:%M:%S] ") + str(msg) + "\n")
            self.log.see("end")
            self.log.configure(state="disabled")
        except Exception:  # noqa: BLE001
            pass

    def _set_status(self, text: str, color: str = theme.FG_SOFT) -> None:
        self._status_state = ("raw", text, {})
        self._status_color = color
        try:
            self.status_lbl.configure(text=text, text_color=color)
        except Exception:  # noqa: BLE001
            pass

    def _set_status_key(self, key: str, color: str = theme.FG_SOFT, **kw) -> None:
        self._status_state = ("key", key, kw)
        self._status_color = color
        try:
            self.status_lbl.configure(text=i18n.t(key, **kw), text_color=color)
        except Exception:  # noqa: BLE001
            pass

    def _apply_status_state(self) -> None:
        kind, text, kw = self._status_state
        try:
            if kind == "key":
                self.status_lbl.configure(text=i18n.t(text, **kw), text_color=self._status_color)
            else:
                self.status_lbl.configure(text=text, text_color=self._status_color)
        except Exception:  # noqa: BLE001
            pass

    # ---------------------------------------------------------------- progress
    def _on_cancel_click(self) -> None:
        if not self._busy:
            return
        self._cancel.set()
        self._set_status_key("install.cancelling", theme.WARN)
        try:
            self.btn_cancel.configure(state="disabled")
        except Exception:  # noqa: BLE001
            pass

    def _reset_progress(self, title: str = "") -> None:
        self._prog = {
            "active": True, "done": 0, "total": None, "t0": time.monotonic(),
            "samples": [], "rate": 0.0, "phase": "preparing", "title": title,
        }
        try:
            self.progress.stop_pulse()
            self.progress.snap(0.0)
            self.progress.start_pulse(indeterminate=True)
            self.progress_lbl.configure(text=i18n.t("install.preparing") + "…")
        except Exception:  # noqa: BLE001
            pass

    def _on_progress(self, payload) -> None:
        try:
            done, total = payload
        except Exception:  # noqa: BLE001
            return
        now = time.monotonic()
        try:
            done = max(0, int(done or 0))
        except Exception:  # noqa: BLE001
            done = 0
        try:
            total = int(total) if total else None
        except Exception:  # noqa: BLE001
            total = None
        p = self._prog
        prev = p["done"]
        if done + (1 << 20) < prev:
            # done went backwards -> new phase (e.g. SHA-256 verification restarts at 0)
            p["phase"] = "verifying"
            p["samples"] = []
            p["t0"] = now
        elif p["phase"] in ("", "preparing"):
            p["phase"] = "downloading"
        p["done"] = done
        p["total"] = total
        # moving-average speed over a ~2 s window
        samples = p["samples"]
        samples.append((now, done))
        while len(samples) > 2 and now - samples[0][0] > 2.5:
            samples.pop(0)
        if len(samples) >= 2:
            dt = samples[-1][0] - samples[0][0]
            dd = samples[-1][1] - samples[0][1]
            if dt > 0.05 and dd >= 0:
                p["rate"] = dd / dt
        active = p["active"]
        if not active:
            return
        try:
            if total and total > 0 and p["phase"] != "verifying":
                if getattr(self.progress, "_indeterminate", False):
                    self.progress.stop_pulse(value=done / float(total))
                    self.progress.start_pulse(indeterminate=False)
                self.progress.set(done / float(total))
            else:
                self.progress.start_pulse(indeterminate=True)
        except Exception:  # noqa: BLE001
            pass
        self._render_progress()

    def _eta_seconds(self) -> Optional[float]:
        p = self._prog
        total = p.get("total")
        done = p.get("done", 0)
        rate = p.get("rate", 0.0)
        if total and total > 0 and done < total and rate > 2048:
            remain = (total - done) / rate
            if 0 <= remain < 48 * 3600:
                return remain
        return None

    def _render_progress(self) -> None:
        p = self._prog
        total = p.get("total")
        done = p.get("done", 0)
        rate = p.get("rate", 0.0)
        eta_s = self._eta_seconds()
        lang = i18n.current_language()
        phase = p.get("phase", "")
        eta = theme.format_eta(eta_s, lang) if eta_s is not None else ""
        rate_txt = theme.format_rate(rate, lang) if rate > 0 else ""
        done_txt = theme.format_size(done, lang)
        try:
            if phase == "verifying":
                prefix = i18n.t("install.verifying")
                if total:
                    pct = int(round(100.0 * min(1.0, done / float(total))))
                    text = "%s · %s%% · %s / %s" % (prefix, pct, done_txt,
                                                    theme.format_size(total, lang))
                else:
                    text = "%s · %s" % (prefix, done_txt)
            elif total and total > 0:
                pct = int(round(100.0 * min(1.0, done / float(total))))
                total_txt = theme.format_size(total, lang)
                if rate_txt and eta:
                    text = i18n.t("install.progress_detail", pct=pct, done=done_txt,
                                  total=total_txt, rate=rate_txt,
                                  eta=i18n.t("install.eta_left", eta=eta))
                else:
                    text = i18n.t("install.progress_detail_unknown", pct=pct, done=done_txt,
                                  total=total_txt, rate=rate_txt or "…")
            else:
                if rate_txt and eta:
                    text = i18n.t("install.progress_detail_nototal", done=done_txt,
                                  rate=rate_txt, eta=i18n.t("install.eta_left", eta=eta))
                elif rate_txt:
                    text = i18n.t("install.progress_detail_nototal_norate", done=done_txt,
                                  rate=rate_txt)
                else:
                    text = i18n.t("install.progress_unknown")
            self.progress_lbl.configure(text=text)
        except Exception:  # noqa: BLE001
            pass

    # ---------------------------------------------------------------- tasks
    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        state = "disabled" if busy else "normal"
        for b in (self.btn_driver, self.btn_base, self.btn_fs, self.btn_fs_all,
                  self.btn_refresh, self.btn_add_acc):
            try:
                b.configure(state=state)
            except Exception:  # noqa: BLE001
                pass
        try:
            self.btn_cancel.configure(state="normal" if busy else "disabled")
        except Exception:  # noqa: BLE001
            pass
        try:
            if busy:
                self.work_lbl.grid()
                if self._spinner is not None:
                    self._spinner.start()
            else:
                if self._spinner is not None:
                    self._spinner.stop()
                self.work_lbl.grid_remove()
        except Exception:  # noqa: BLE001
            pass

    def _run_task(self, title_key: str, fn, on_done: Optional[Callable[[dict], None]] = None) -> None:
        if self._busy:
            self._set_status_key("install.busy_wait", WARN)
            return
        title = i18n.t(title_key)
        self._cancel = threading.Event()
        self._set_busy(True)
        self._reset_progress(title)
        self._set_status_key("install.task_running", theme.FG, title=title)
        self._append_log("=== " + title + " ===")

        def progress(done, total):
            self._q_put("progress", (done, total))

        def log(msg):
            self._q_put("log", i18n.external(str(msg)))

        def work():
            res: dict
            try:
                res = fn(progress=progress, log=log, cancel=self._cancel.is_set)
                if not isinstance(res, dict):
                    res = {"ok": bool(res)}
            except Exception as exc:  # noqa: BLE001
                res = {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
                log(traceback.format_exc(limit=4))
            self._q_put("done", {"title_key": title_key, "title": title, "res": res,
                                 "cb": on_done})

        threading.Thread(target=work, daemon=True).start()

    def _on_task_done(self, payload: dict) -> None:
        title_key = payload.get("title_key") or ""
        if title_key:
            title = i18n.t(title_key)
        else:
            title = payload.get("title") or ""
        res = payload["res"] or {}
        cb = payload.get("cb")
        self._set_busy(False)
        self._prog["active"] = False
        try:
            self.progress.stop_pulse()
            self.progress.set(1.0 if res.get("ok") else 0.0)
            self.progress_lbl.configure(text="")
        except Exception:  # noqa: BLE001
            pass
        if res.get("ok"):
            msg = res.get("message") or i18n.t("install.task_done", title=title)
            msg = i18n.external(str(msg))
            self._set_status(msg, theme.GOOD)
            self._append_log(i18n.t("install.log_ok", msg))
            if res.get("needs_reboot"):
                self._ask_reboot()
        else:
            err = res.get("error") or i18n.t("install.task_error", title=title)
            err = i18n.external(str(err))
            self._set_status(err, theme.BAD)
            self._append_log(i18n.t("install.log_error", err))
            if res.get("message"):
                self._append_log(i18n.t("install.log_hint", i18n.external(str(res["message"]))))
        self.refresh()
        if cb:
            try:
                cb(res)
            except Exception:  # noqa: BLE001
                pass

    def _ask_reboot(self) -> None:
        if not plat.IS_WIN:
            return
        try:
            yes = messagebox.askyesno(
                "VirtualLive",
                i18n.t("install.reboot_question"),
                parent=self.winfo_toplevel(),
            )
        except Exception:  # noqa: BLE001
            yes = False
        if yes:
            try:
                subprocess.Popen(["shutdown", "/r", "/t", "8", "/c",
                                  i18n.t("install.reboot_cmd")])
                self._append_log(i18n.t("install.reboot_scheduled"))
            except Exception as exc:  # noqa: BLE001
                self._append_log(i18n.t("install.reboot_failed", exc))

    # ---------------------------------------------------------------- refresh
    def refresh(self) -> None:
        threading.Thread(target=self._refresh_worker, daemon=True).start()

    def _refresh_worker(self) -> None:
        try:
            rep = installer.environment_report()
        except Exception as exc:  # noqa: BLE001
            rep = {"error": repr(exc)}
        self._last_report = rep
        self._q.put(("report", rep))

    def _apply_report(self, rep: dict) -> None:
        self._last_report = rep
        cable = rep.get("cable", {})
        base = rep.get("base_models", {})
        fs = rep.get("fs_models", {})
        voices = rep.get("voices", {})
        accs = rep.get("accounts", {})
        self._cable_installed = bool(cable.get("installed"))
        all_ready = bool(cable.get("installed") and base.get("installed")
                         and fs.get("installed") and voices.get("installed"))
        if all_ready:
            self.summary_lbl.configure(text=i18n.t("install.all_ready"), text_color=theme.GOOD)
        else:
            left = []
            if not cable.get("installed"):
                left.append(i18n.t("install.left.cable"))
            if not base.get("installed"):
                left.append(i18n.t("install.left.base"))
            if not fs.get("installed"):
                left.append(i18n.t("install.left.fs"))
            if not voices.get("installed"):
                left.append(i18n.t("install.left.voice"))
            self.summary_lbl.configure(text=i18n.t("install.left", items=", ".join(left)),
                                       text_color=theme.WARN)

        # env rows
        for w in self.env_box.winfo_children():
            try:
                w.destroy()
            except Exception:  # noqa: BLE001
                pass
        cable_name = cable.get("output") or cable.get("input") or ""
        cable_detail = cable_name + (" — " + i18n.t("install.env.installed") if cable.get("installed")
                                     else " — " + i18n.t("install.env.not_installed"))
        fs_missing = [k for k, ok in (("inswapper", fs.get("inswapper")),
                                      ("buffalo_l", fs.get("buffalo")),
                                      ("gfpgan", fs.get("enhancer"))) if not ok]
        rows = [
            ("install.env.cable", bool(cable.get("installed")), cable_detail),
            ("install.env.base", bool(base.get("installed")),
             i18n.t("install.env.base_installed") if base.get("installed")
             else i18n.t("install.env.base_missing", items=", ".join(base.get("missing") or []))),
            ("install.env.fs", bool(fs.get("installed")),
             i18n.t("install.env.fs_installed") if fs.get("installed")
             else i18n.t("install.env.fs_missing", items=", ".join(fs_missing))),
            ("install.env.voices", bool(voices.get("installed")),
             i18n.t("install.env.voices_count", count=voices.get("count", 0),
                    default=voices.get("default") or "—")
             if voices.get("installed") else i18n.t("install.env.voices_empty")),
            ("install.env.accounts", bool(accs.get("installed")),
             i18n.t("install.env.accounts_count", count=accs.get("count", 0))
             if accs.get("installed") else i18n.t("install.env.accounts_none")),
            ("install.env.ssh", bool(rep.get("ssh_key")),
             i18n.t("install.env.yes") if rep.get("ssh_key") else i18n.t("install.env.ssh_auto")),
            ("install.env.colab", bool(rep.get("colab_cli")),
             i18n.t("install.env.bundled") if rep.get("colab_cli") else i18n.t("install.env.not_found")),
        ]
        for i, (name_key, ok, detail) in enumerate(rows):
            line = ctk.CTkFrame(self.env_box, fg_color="transparent")
            line.grid(row=i, column=0, sticky="ew", pady=2)
            line.grid_columnconfigure(1, weight=1)
            ctk.CTkLabel(line, text=("✓" if ok else "○"), text_color=(theme.GOOD if ok else theme.WARN),
                         font=_font(13, "bold"), width=24,
                         anchor="w").grid(row=0, column=0, sticky="w")
            ctk.CTkLabel(line, text=i18n.t(name_key), text_color=theme.FG, font=_font(12),
                         anchor="w", width=290).grid(row=0, column=1, sticky="w")
            ctk.CTkLabel(line, text=detail, text_color=theme.DIM, font=_font(11), anchor="w",
                         justify="left", wraplength=560).grid(row=0, column=2, sticky="w")

        # driver
        if cable.get("installed"):
            self.drv_state.configure(
                text=i18n.t("install.drv.installed", name=cable_name or i18n.t("install.drv.yes")),
                text_color=theme.GOOD)
        else:
            self.drv_state.configure(text=i18n.t("install.drv.not_installed"), text_color=theme.WARN)
        self._refresh_driver_texts()
        try:
            self.btn_driver.configure(state=("normal" if not self._busy else "disabled"))
        except Exception:  # noqa: BLE001
            pass

        # models
        if base.get("installed"):
            self.base_state.configure(
                text=i18n.t("install.base_state_installed", dir=base.get("dir", "")),
                text_color=theme.GOOD)
            self.btn_base.configure(text=i18n.t("install.base_models_btn_done"))
        else:
            self.base_state.configure(
                text=i18n.t("install.base_state_missing", items=", ".join(base.get("missing") or [])),
                text_color=theme.WARN)
            self.btn_base.configure(text=i18n.t("install.base_models_btn"))
        fs_bits = [
            "inswapper ✓" if fs.get("inswapper") else "inswapper ✗",
            "buffalo_l ✓" if fs.get("buffalo") else "buffalo_l ✗",
            "GFPGAN ✓" if fs.get("enhancer") else i18n.t("install.fs_state_gfpgan_opt"),
        ]
        self.fs_state.configure(
            text=("✓ " if fs.get("installed") else "") + " · ".join(fs_bits) + "  ·  " + fs.get("dir", ""),
            text_color=theme.GOOD if fs.get("installed") else theme.WARN)

        # voices
        items = voices.get("items") or []
        self._voices_count = len(items)
        if items:
            lines = []
            for v in items[:12]:
                bits = []
                if v.get("register"):
                    bits.append(str(v["register"]))
                if v.get("epochs"):
                    bits.append(i18n.t("install.voices_epochs", n=v["epochs"]))
                lines.append("• %s%s" % (v.get("name") or v.get("id"),
                                         (" (" + ", ".join(bits) + ")") if bits else ""))
            self.voices_lbl.configure(text=i18n.t("install.voices_installed",
                                                  lines="\n".join(lines)), text_color=theme.FG)
        else:
            self.voices_lbl.configure(text=i18n.t("install.voices_none"), text_color=theme.WARN)
        self._rebuild_catalog()
        self._accounts = accs
        self._apply_accounts(accs)

    def _apply_accounts(self, accs: dict) -> None:
        self._accounts = accs or {}
        items = (accs or {}).get("items") or []
        if items:
            lines = []
            try:
                import colab_runtime as wc  # noqa: PLC0415
                active = wc.active_account()
            except Exception:  # noqa: BLE001
                active = 0
            for a in items:
                mark = " ★" if a.get("n") == active else ""
                lines.append("• №%s — %s%s" % (a.get("n"),
                                               a.get("email") or i18n.t("install.accounts_email_none"),
                                               mark))
            self.accounts_lbl.configure(
                text=i18n.t("install.accounts_connected", count=len(items), lines="\n".join(lines)),
                text_color=theme.FG)
        else:
            self.accounts_lbl.configure(text=i18n.t("install.accounts_none"), text_color=theme.WARN)

    def _rebuild_catalog(self) -> None:
        for w in self.catalog_box.winfo_children():
            try:
                w.destroy()
            except Exception:  # noqa: BLE001
                pass
        try:
            cat = catalog.voice_catalog()
        except Exception:  # noqa: BLE001
            cat = []
        present = {v.get("id") for v in (self._last_report.get("voices", {}).get("items") or [])}
        for row, entry in enumerate(cat):
            eid = entry.get("id") or ""
            line = ctk.CTkFrame(self.catalog_box, fg_color=theme.CARD_2, corner_radius=18,
                                border_width=1, border_color=theme.BORDER_SOFT)
            line.grid(row=row, column=0, sticky="ew", pady=(0, 8))
            line.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(line, text=i18n.tr(entry.get("name") or eid), text_color=theme.FG,
                         font=_font(12, "bold"), anchor="w").grid(row=0, column=0, sticky="w",
                                                                  padx=16, pady=(10, 0))
            ctk.CTkLabel(line, text=i18n.tr(entry.get("description") or ""), text_color=theme.DIM,
                         font=_font(11), anchor="w", justify="left",
                         wraplength=640).grid(row=1, column=0, sticky="w", padx=16, pady=(2, 10))
            already = eid in present
            btn = widgets.PillButton(
                line, text=i18n.t("install.catalog_installed" if already else "install.catalog_download"),
                width=170, height=34, corner_radius=17, border_width=1,
                fg_color=(theme.CARD_3 if already else theme.PRIMARY_FILL),
                hover_color=(theme.CARD_3 if already else theme.PRIMARY_HOVER),
                border_color=(theme.BORDER if already else theme.PRIMARY_FILL),
                text_color=(theme.DIM if already else theme.PRIMARY_TEXT),
                font=_font(11, "bold"), state=("disabled" if already else "normal"),
                command=lambda e=entry: self.install_voice(e))
            btn.grid(row=0, column=1, rowspan=2, sticky="e", padx=16, pady=12)

    # ---------------------------------------------------------------- actions
    def install_driver(self) -> None:
        if drivers.virtual_cable_installed():
            self._set_status_key("install.cable_already", theme.GOOD)
            self.refresh()
            return
        self._run_task("install.task.driver", drivers.install_virtual_cable,
                       on_done=lambda _r: self.refresh())

    def install_base_models(self) -> None:
        self._run_task("install.task.base", installer.install_base_models,
                       on_done=lambda _r: self.refresh())

    def install_fs_models(self) -> None:
        enh = bool(self.enh_var.get())
        self._run_task("install.task.fs",
                       lambda **kw: installer.install_fs_models(include_enhancer=enh, **kw),
                       on_done=lambda _r: self.refresh())

    def install_everything(self) -> None:
        def fn(progress=None, log=None, cancel=None):
            steps = []
            if not paths.base_models_ready():
                steps.append(("install.step.base", installer.install_base_models))
            fs = paths.fs_models_state()
            if not (fs.get("inswapper") and fs.get("buffalo")):
                enh = bool(self.enh_var.get())
                steps.append(("install.step.fs",
                              lambda **kw: installer.install_fs_models(include_enhancer=enh, **kw)))
            if not steps:
                return {"ok": True, "message": i18n.t("install.models_already")}
            errors = []
            for title_key, f in steps:
                title = i18n.t(title_key)
                if log:
                    log("--- " + title + " ---")
                r = f(progress=progress, log=log, cancel=cancel)
                if not r.get("ok"):
                    errors.append("%s: %s" % (title, i18n.external(str(r.get("error") or i18n.t("install.error_word")))))
                    if r.get("error") and ("отмен" in str(r.get("error")).lower()
                                           or "cancel" in str(r.get("error")).lower()):
                        break
            if errors:
                return {"ok": False, "error": "; ".join(errors)}
            return {"ok": True, "message": i18n.t("install.models_installed")}
        self._run_task("install.task.models", fn, on_done=lambda _r: self.refresh())

    def install_voice(self, entry: dict) -> None:
        name = entry.get("name") or entry.get("id") or ""
        self._run_task("install.task.voice",
                       lambda **kw: installer.install_voice_from_catalog(entry, **kw),
                       on_done=self._voice_done)
        try:
            # re-render the task title with the voice name in the current language
            self._set_status_key("install.task_running", theme.FG,
                                 title=i18n.t("install.task.voice", name=i18n.tr(name)))
            self._prog["title"] = i18n.t("install.task.voice", name=i18n.tr(name))
        except Exception:  # noqa: BLE001
            pass

    def _voice_done(self, res: dict) -> None:
        self.refresh()
        if res.get("ok"):
            self._notify_voices_changed()
            if self.switch_cb:
                self._set_status_key("install.voice_installed_hint", theme.GOOD)

    def _notify_voices_changed(self) -> None:
        if self.on_voices_changed:
            try:
                self.on_voices_changed()
            except Exception:  # noqa: BLE001
                pass

    def add_voice_file(self) -> None:
        try:
            path = filedialog.askopenfilename(
                title=i18n.t("install.pick_voice_archive"),
                filetypes=[(i18n.t("install.filetype_voice_archive"), "*.zip *.mimivoice"),
                           (i18n.t("install.filetype_all"), "*.*")],
                parent=self.winfo_toplevel(),
            )
        except Exception:  # noqa: BLE001
            path = ""
        if not path:
            return
        name = os.path.splitext(os.path.basename(path))[0]
        self._run_task("install.task.voice_file",
                       lambda **kw: installer.install_voice_from_file(path, name=name, log=kw.get("log")),
                       on_done=self._voice_done)

    def add_voice_url(self) -> None:
        try:
            url = simpledialog.askstring(
                i18n.t("install.voice_url_title"),
                i18n.t("install.voice_url_prompt"),
                parent=self.winfo_toplevel(),
            )
        except Exception:  # noqa: BLE001
            url = None
        if not url:
            return
        url = url.strip()
        if not url.lower().startswith(("http://", "https://")):
            messagebox.showerror("VirtualLive", i18n.t("install.url_invalid"),
                                 parent=self.winfo_toplevel())
            return
        self._run_task("install.task.voice_url",
                       lambda **kw: installer.install_voice_from_url(url, **kw),
                       on_done=self._voice_done)

    def add_account(self) -> None:
        if self.on_add_account:
            try:
                self.on_add_account()
                return
            except Exception as exc:  # noqa: BLE001
                self._append_log(i18n.t("install.login_start_failed", exc))
        # Fallback: use VoiceTab's login flow if available in the shell.
        try:
            top = self.winfo_toplevel()
            voice_tab = getattr(top, "voice_tab", None)
            if voice_tab is not None and hasattr(voice_tab, "add_account"):
                voice_tab.add_account()
                return
        except Exception:  # noqa: BLE001
            pass
        self._set_status_key("install.login_on_voice_tab", theme.WARN)

    def refresh_accounts(self) -> None:
        try:
            if paths.VOICE_DIR not in sys.path:
                sys.path.insert(0, paths.VOICE_DIR)
            import colab_runtime as wc  # noqa: PLC0415
            items = wc.list_accounts()
            self._apply_accounts({"items": items, "installed": bool(items)})
        except Exception as exc:  # noqa: BLE001
            self.accounts_lbl.configure(
                text=i18n.t("install.accounts_read_failed", exc), text_color=theme.BAD)

    # ---------------------------------------------------------------- lifecycle
    def shutdown(self) -> None:
        self._shutdown_done = True
        try:
            self._cancel.set()
        except Exception:  # noqa: BLE001
            pass
        try:
            if self._spinner is not None:
                self._spinner.stop()
            self.progress.stop_pulse()
        except Exception:  # noqa: BLE001
            pass


__all__ = ["InstallTab"]
