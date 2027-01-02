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


# --- Google permissions (Colab only) section: Russian literals -> English ----
# Registered in the shared i18n table so ``i18n.tr`` / ``i18n.trf`` (the same
# pattern used by the Voice/Face-swap tabs) work for this section and are picked
# up by retranslation.  English is the default language of the app.
_OAUTH_RU_EN = {
    "Проверка разрешений Google (только чтение)": "Google permissions check (read-only)",
    "Запрашиваем у Google (только Colab): %s — без Google Диска, профиля и cloud-platform.":
        "Requested from Google (Colab only): %s — no Google Drive, profile or cloud-platform.",
    "Выдано: —": "Granted: —",
    "Выдано: — (старый доступ отозван)": "Granted: — (old grant revoked)",
    "Выдано: вход не выполнен": "Granted: not signed in",
    "Выдано: неизвестно": "Granted: unknown",
    "Выдано: неизвестно (проверка недоступна)": "Granted: unknown (inspection unavailable)",
    "Выдано: неизвестно (в токене нет списка разрешений)":
        "Granted: unknown (the token has no scope list)",
    "неизвестно (в токене нет списка разрешений)": "unknown (the token has no scope list)",
    "Выдано аккаунту №%d (%s): %s": "Granted to account #%d (%s): %s",
    "Нет добавленных аккаунтов": "No accounts added",
    "Проверка разрешений…": "Checking permissions…",
    "ожидает входа": "awaiting sign-in",
    "выдано: %s": "granted: %s",
    "не выполнен вход": "not signed in",
    "Переподключение не завершено — время ожидания истекло.":
        "Reconnect did not finish — the wait timed out.",
    "Статус не получен — нажмите «Обновить разрешения».":
        "Status not received — click “Refresh permissions”.",
    "Проверка разрешений недоступна: %r": "Permission inspection unavailable: %r",
    "Вход не выполнен — нажмите «Войти через Google…».":
        "Not signed in — click “Sign in with Google…”.",
    "⚠ Список разрешений неизвестен — войдите снова.":
        "⚠ Scope list unknown — sign in again.",
    "⚠ Старый доступ отозван, вход не завершён — нажмите «Переподключить Google (только Colab)».":
        "⚠ Old grant revoked, sign-in not finished — click “Reconnect Google (Colab only)”.",
    "✓ Только Colab — лишних разрешений нет":
        "✓ Colab only — no extra permissions",
    "⚠ Старые разрешения: %s — войдите снова, чтобы их отозвать.":
        "⚠ Legacy permissions: %s — sign in again to drop them.",
    "⚠ Другие лишние разрешения: %s — войдите снова, чтобы их отозвать.":
        "⚠ Other extra permissions: %s — sign in again to drop them.",
    "⚠ Нет обязательных разрешений: %s": "⚠ Missing required scopes: %s",
    "⚠ Разрешения отличаются от Colab-only — войдите снова.":
        "⚠ Permissions differ from Colab-only — sign in again.",
    "Существующие аккаунты (от прежних версий или входа через colab-cli) хранят старые разрешения, включая Google Диск. Сокращение списка в приложении не меняет уже выданный Google доступ — нажмите «Переподключить Google (только Colab)»: старый доступ будет отозван, затем вход запросит только три разрешения Colab. Вручную: myaccount.google.com/permissions.":
        "Existing accounts (from earlier versions or colab-cli login) still hold old permissions, "
        "including Google Drive. Saving a shorter list in the app does not change what Google "
        "already granted — click “Reconnect Google (Colab only)”: the old grant is revoked, then "
        "sign-in asks only for the three Colab scopes. Manual revoke: myaccount.google.com/permissions.",
    "Переподключить Google (только Colab)": "Reconnect Google (Colab only)",
    "↻ Обновить разрешения": "↻ Refresh permissions",
    "Сначала добавьте Google-аккаунт.": "Add a Google account first.",
    "Переподключение Google (только Colab): аккаунт №%d":
        "Reconnecting Google (Colab only): account #%d",
    "Переподключение аккаунта №%d — откроется браузер…":
        "Reconnecting account #%d — a browser tab will open…",
    "Не найден login_helper: %s": "login_helper not found: %s",
    "Не найден Python с colab-cli и google-auth (runtime/python).":
        "No Python with colab-cli and google-auth found (runtime/python).",
    "Открыл браузер: выберите Google-аккаунт и разрешите доступ (только Colab).":
        "Browser opened: choose the Google account and allow access (Colab only).",
    "Не удалось открыть браузер: %r — откройте ссылку вручную":
        "Could not open the browser: %r — open the link manually",
    "Аккаунт №%d переподключён — запрошены только разрешения Colab.":
        "Account #%d reconnected — only Colab scopes were requested.",
    "Не удалось отозвать старый доступ Google — текущий токен сохранён и продолжает работать.":
        "Could not revoke the old Google grant — the current token was kept and keeps working.",
    "Переподключение не завершено (код %d) — можно повторить.":
        "Reconnect did not finish (code %d) — you can retry.",
    "Не удалось запустить переподключение: %r": "Could not start reconnect: %r",
    "Обновляю список аккаунтов и разрешений…": "Refreshing accounts and permissions…",
    "[oauth] проверка разрешений недоступна: %s": "[oauth] permission inspection unavailable: %s",
}
try:  # keep tr/trf/auto working without touching vl/i18n.py (outside this patch's scope)
    for _ru, _en in _OAUTH_RU_EN.items():
        i18n.RU_EN.setdefault(_ru, _en)
except Exception:  # noqa: BLE001
    pass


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
        self._upd_card = self._make_card(scroll, 7, "install.step.updates", "install.step.updates.sub")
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

        # Google permissions (Colab only): requested vs granted scopes, legacy
        # Drive/profile/cloud warning and a "Reconnect" action.  Read-only local
        # inspection (never touches the network); all texts are localised with
        # i18n.tr/trf and re-rendered on language switch.
        orow = ctk.CTkFrame(arow, fg_color=theme.CARD_2, corner_radius=16,
                            border_width=1, border_color=theme.BORDER_SOFT)
        orow.grid(row=3, column=0, sticky="ew", pady=(14, 0))
        orow.grid_columnconfigure(0, weight=1)
        self.oauth_head = ctk.CTkLabel(
            orow, text=i18n.tr("Проверка разрешений Google (только чтение)"),
            text_color=theme.DIM, font=_font(11, "bold"), anchor="w", justify="left")
        self.oauth_head.grid(row=0, column=0, sticky="w", padx=16, pady=(12, 2))
        self._reg(lambda: self.oauth_head.configure(
            text=i18n.tr("Проверка разрешений Google (только чтение)")))
        self.oauth_req_lbl = ctk.CTkLabel(orow, text="", text_color=theme.FG,
                                          font=_font(11), anchor="w", justify="left",
                                          wraplength=840)
        self.oauth_req_lbl.grid(row=1, column=0, sticky="w", padx=16, pady=(2, 6))
        self._reg(self._refresh_oauth_texts)
        self.oauth_sel_row = ctk.CTkFrame(orow, fg_color="transparent")
        self.oauth_sel_row.grid(row=2, column=0, sticky="w", padx=16, pady=(0, 6))
        self.oauth_acc_menu = ctk.CTkOptionMenu(
            self.oauth_sel_row, values=["—"], width=300, command=self._on_oauth_account_selected,
            **theme.menu_kwargs(height=32, corner_radius=16, font=_font(11)))
        self.oauth_acc_menu.pack(side="left")
        self.oauth_acc_menu.set("—")
        self.btn_oauth_refresh = self._button(
            self.oauth_sel_row, "install.refresh_list", self._oauth_refresh_clicked,
            height=32, width=190, font_size=11)
        self.btn_oauth_refresh.pack(side="left", padx=(10, 0))
        self.oauth_granted_lbl = ctk.CTkLabel(orow, text="", text_color=theme.FG,
                                              font=_font(11), anchor="w", justify="left",
                                              wraplength=840)
        self.oauth_granted_lbl.grid(row=3, column=0, sticky="w", padx=16, pady=(0, 2))
        self.oauth_warn_lbl = ctk.CTkLabel(orow, text="", text_color=theme.FG,
                                           font=_font(11, "bold"), anchor="w", justify="left",
                                           wraplength=840)
        self.oauth_warn_lbl.grid(row=4, column=0, sticky="w", padx=16, pady=(0, 4))
        self.oauth_note_lbl = ctk.CTkLabel(
            orow, text="", text_color=theme.DIM, font=_font(10), anchor="w",
            justify="left", wraplength=840)
        self.oauth_note_lbl.grid(row=5, column=0, sticky="w", padx=16, pady=(0, 6))
        obtn = ctk.CTkFrame(orow, fg_color="transparent")
        obtn.grid(row=6, column=0, sticky="w", padx=16, pady=(0, 12))
        self.btn_reconnect_oauth = widgets.PillButton(
            obtn, text=i18n.tr("Переподключить Google (только Colab)"),
            command=self.reconnect_google,
            **theme.pill_kwargs(primary=False, height=36,
                                font=_font(11), width=330, corner_radius=18))
        self.btn_reconnect_oauth.pack(side="left")
        self._reg(lambda: self.btn_reconnect_oauth.configure(
            text=i18n.tr("Переподключить Google (только Colab)")))
        self._oauth_accounts: list[dict] = []
        self._oauth_sel_n: int = 0
        self._oauth_busy: bool = False
        self._oauth_syncing: bool = False
        self._oauth_ready: bool = False
        self._oauth_error: str = ""
        self._reconnect_proc = None
        self._reconnect_thread = None
        self._apply_oauth_ui()

        # --- manage account: revoke Google access / remove account ---------
        mrow = ctk.CTkFrame(arow, fg_color=theme.CARD_2, corner_radius=16,
                            border_width=1, border_color=theme.BORDER_SOFT)
        mrow.grid(row=4, column=0, sticky="ew", pady=(12, 0))
        mrow.grid_columnconfigure(0, weight=1)
        self.accmgr_head = ctk.CTkLabel(
            mrow, text=i18n.t("install.accmgr.title"),
            text_color=theme.DIM, font=_font(11, "bold"), anchor="w", justify="left")
        self.accmgr_head.grid(row=0, column=0, sticky="w", padx=16, pady=(12, 2))
        self._reg(lambda: self.accmgr_head.configure(text=i18n.t("install.accmgr.title")))
        self.accmgr_note = ctk.CTkLabel(
            mrow, text=i18n.t("install.accmgr.note"), text_color=theme.DIM,
            font=_font(10), anchor="w", justify="left", wraplength=840)
        self.accmgr_note.grid(row=1, column=0, sticky="w", padx=16, pady=(0, 8))
        self._reg(lambda: self.accmgr_note.configure(text=i18n.t("install.accmgr.note")))
        msel = ctk.CTkFrame(mrow, fg_color="transparent")
        msel.grid(row=2, column=0, sticky="w", padx=16, pady=(0, 6))
        self.accmgr_lbl = ctk.CTkLabel(msel, text=i18n.t("install.accmgr.selector"),
                                       text_color=theme.DIM, font=_font(11))
        self.accmgr_lbl.pack(side="left", padx=(0, 8))
        self._reg(lambda: self.accmgr_lbl.configure(text=i18n.t("install.accmgr.selector")))
        self.accmgr_menu = ctk.CTkOptionMenu(
            msel, values=["—"], width=330, command=self._on_accmgr_selected,
            **theme.menu_kwargs(height=32, corner_radius=16, font=_font(11)))
        self.accmgr_menu.pack(side="left")
        self.accmgr_menu.set("—")
        mbtns = ctk.CTkFrame(mrow, fg_color="transparent")
        mbtns.grid(row=3, column=0, sticky="w", padx=16, pady=(0, 12))
        self.btn_acc_revoke = widgets.PillButton(
            mbtns, text=i18n.t("install.accmgr.revoke"), command=self.revoke_selected_account,
            **theme.pill_kwargs(primary=False, height=36, font=_font(11), width=260, corner_radius=18))
        self.btn_acc_revoke.pack(side="left")
        self._reg(lambda: self.btn_acc_revoke.configure(text=i18n.t("install.accmgr.revoke")))
        self.btn_acc_remove = widgets.PillButton(
            mbtns, text=i18n.t("install.accmgr.remove"), command=self.remove_selected_account,
            **theme.pill_kwargs(primary=False, height=36, font=_font(11), width=220, corner_radius=18))
        self.btn_acc_remove.pack(side="left", padx=(10, 0))
        self._reg(lambda: self.btn_acc_remove.configure(text=i18n.t("install.accmgr.remove")))
        self.accmgr_manual_lbl = ctk.CTkLabel(
            mbtns, text=i18n.t("install.accmgr.manual_revoke"), text_color=theme.DIM_2,
            font=_font(10))
        self.accmgr_manual_lbl.pack(side="left", padx=(12, 0))
        self._reg(lambda: self.accmgr_manual_lbl.configure(
            text=i18n.t("install.accmgr.manual_revoke")))
        self._accmgr_n: int = 0
        self._accmgr_busy: bool = False
        self._rebuild_accmgr_menu()

        # --- updates card (v1.3.0): auto-check switch, Check now, download+install
        urow = ctk.CTkFrame(self._upd_card, fg_color="transparent")
        urow.grid(row=1, column=0, sticky="ew", padx=18, pady=(2, 14))
        urow.grid_columnconfigure(0, weight=1)
        self.upd_cur_lbl = ctk.CTkLabel(
            urow, text=i18n.t("install.update.current", version=paths.APP_VERSION),
            text_color=theme.FG, font=_font(12), anchor="w", justify="left")
        self.upd_cur_lbl.grid(row=0, column=0, sticky="w", pady=(0, 8))
        self._reg(lambda: self.upd_cur_lbl.configure(
            text=i18n.t("install.update.current", version=paths.APP_VERSION)))
        self.upd_auto_var = ctk.BooleanVar(value=True)
        try:
            import vl.updater as _upd_mod  # noqa: PLC0415
            self.upd_auto_var.set(bool(_upd_mod.auto_check_enabled()))
        except Exception:  # noqa: BLE001
            pass
        self.upd_auto_sw = ctk.CTkSwitch(
            urow, text=i18n.t("install.update.auto"), variable=self.upd_auto_var,
            command=self._on_upd_auto_toggled, font=_font(11),
            **theme.switch_kwargs(text_color=theme.DIM))
        self.upd_auto_sw.grid(row=1, column=0, sticky="w", pady=(0, 8))
        self._reg(lambda: self.upd_auto_sw.configure(text=i18n.t("install.update.auto")))
        self.upd_state_lbl = ctk.CTkLabel(
            urow, text="", text_color=theme.DIM, font=_font(11), anchor="w", justify="left",
            wraplength=840)
        self.upd_state_lbl.grid(row=2, column=0, sticky="w", pady=(0, 4))
        self.upd_notes_lbl = ctk.CTkLabel(
            urow, text="", text_color=theme.DIM, font=_font(10), anchor="w", justify="left",
            wraplength=840)
        self.upd_notes_lbl.grid(row=3, column=0, sticky="w", pady=(0, 6))
        ubtns = ctk.CTkFrame(urow, fg_color="transparent")
        ubtns.grid(row=4, column=0, sticky="w")
        self.btn_upd_check = widgets.PillButton(
            ubtns, text=i18n.t("install.update.check"), command=self.check_updates_now,
            **theme.pill_kwargs(primary=False, height=36, font=_font(11), width=210, corner_radius=18))
        self.btn_upd_check.pack(side="left")
        self._reg(lambda: self.btn_upd_check.configure(text=i18n.t("install.update.check")))
        self.btn_upd_install = widgets.PillButton(
            ubtns, text=i18n.t("install.update.download", version=""), command=self.download_and_install_update,
            **theme.pill_kwargs(primary=True, height=36, font=_font(11), width=300, corner_radius=18))
        self.btn_upd_install.pack(side="left", padx=(10, 0))
        self.btn_upd_release = self._button(
            ubtns, "install.update.release_page",
            lambda: plat.open_url(self._upd_release_url()), height=36, width=230, font_size=11)
        self.btn_upd_release.pack(side="left", padx=(10, 0))
        self.upd_manual_lbl = ctk.CTkLabel(
            urow, text=i18n.t("install.update.manual_note"), text_color=theme.DIM_2,
            font=_font(10), anchor="w", justify="left", wraplength=840)
        self.upd_manual_lbl.grid(row=5, column=0, sticky="w", pady=(8, 0))
        self._reg(lambda: self.upd_manual_lbl.configure(text=i18n.t("install.update.manual_note")))
        self._upd_info: dict = {}
        self._upd_busy: bool = False
        self._apply_update_ui()
        self.after(700, self._maybe_auto_check_updates)

        # about card
        self.about_lbl = ctk.CTkLabel(
            self._about_card,
            text=i18n.t("install.about_text", version=paths.APP_VERSION, url=paths.APP_URL),
            text_color=theme.DIM, font=_font(11), justify="left", anchor="w", wraplength=860)
        self.about_lbl.grid(row=1, column=0, sticky="w", padx=18, pady=(2, 8))
        self._reg(lambda: self.about_lbl.configure(
            text=i18n.t("install.about_text", version=paths.APP_VERSION, url=paths.APP_URL)))
        arow2 = ctk.CTkFrame(self._about_card, fg_color="transparent")
        arow2.grid(row=2, column=0, sticky="w", padx=18, pady=(0, 8))
        for key, cmd in (
            ("install.open_app_dir", lambda: self._open_dir(paths.ROOT)),
            ("install.open_voices_dir", lambda: self._open_dir(paths.VOICES_DIR)),
            ("install.open_models_dir", lambda: self._open_dir(paths.FS_MODELS_DIR)),
            ("install.open_logs", lambda: self._open_dir(paths.LOGS_DIR)),
            ("shell.github", lambda: plat.open_url(paths.APP_URL)),
        ):
            self._button(arow2, key, cmd, height=34, font_size=11).pack(side="left", padx=(0, 8))
        # In-app disclaimer (open-source / no data collection / responsibility)
        # plus reporting + policy links, so the user does not need the README.
        self.about_disc_lbl = ctk.CTkLabel(
            self._about_card, text=i18n.t("install.about_disclaimer"),
            text_color=theme.DIM_2, font=_font(10), justify="left", anchor="w",
            wraplength=860)
        self.about_disc_lbl.grid(row=3, column=0, sticky="w", padx=18, pady=(0, 8))
        self._reg(lambda: self.about_disc_lbl.configure(
            text=i18n.t("install.about_disclaimer")))
        arow3 = ctk.CTkFrame(self._about_card, fg_color="transparent")
        arow3.grid(row=4, column=0, sticky="w", padx=18, pady=(0, 14))
        for key, cmd in (
            ("install.report_bug", lambda: plat.open_url(paths.ISSUES_URL)),
            ("install.report_security", lambda: plat.open_url(paths.SECURITY_URL)),
            ("install.report_privacy", lambda: plat.open_url(paths.PRIVACY_URL)),
            ("install.open_notice", lambda: plat.open_url(paths.NOTICE_URL)),
        ):
            self._button(arow3, key, cmd, height=34, font_size=11).pack(side="left", padx=(0, 8))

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
            self._apply_accounts(self._accounts, sync=False)
            self._refresh_oauth_texts()
            self._rebuild_accmgr_menu()
            self._apply_update_ui()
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
                elif kind == "oauth_report":
                    self._on_oauth_report(payload)
                elif kind == "oauth_log":
                    self._append_log(payload)
                elif kind == "oauth_done":
                    self._on_oauth_done(payload)
                elif kind == "accmgr_busy":
                    self._update_accmgr_buttons()
                elif kind == "accmgr_done":
                    self._on_accmgr_done(payload)
                elif kind == "upd_report":
                    self._on_upd_report(payload)
                elif kind == "upd_downloaded":
                    self._on_upd_downloaded(payload)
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
            if p["phase"] == "verifying":
                # Verifying hashes the file in chunks: show a determinate bar
                # when the size is known (downloads.py emits (0, size)), else
                # fall back to an indeterminate sweep.
                if total and total > 0:
                    if getattr(self.progress, "_indeterminate", False):
                        self.progress.stop_pulse(value=done / float(total))
                        self.progress.start_pulse(indeterminate=False)
                    self.progress.set(done / float(total))
                else:
                    self.progress.start_pulse(indeterminate=True)
            elif total and total > 0:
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
        if p.get("phase") == "verifying":
            return None  # verification has no meaningful network ETA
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

    def _apply_accounts(self, accs: dict, *, sync: bool = True) -> None:
        self._accounts = accs or {}
        self._render_accounts_label((accs or {}).get("items") or [])
        # Keep the Manage-account selector in sync even when no OAuth report is
        # triggered (fresh2: the menu stayed ['—'] until a language switch).
        self._rebuild_accmgr_menu()
        # keep the Google permissions (Colab only) section in sync with the list
        if sync:
            self._oauth_start_sync()

    def _render_accounts_label(self, items: list) -> None:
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
    # ------------------------------------------------- Google permissions (Colab only)
    @staticmethod
    def _oauth_modules():
        """Lazily import oauth_scopes/oauth_inspect from voice/tools (headless-safe)."""
        tools = os.path.join(paths.VOICE_DIR, "tools")
        if tools not in sys.path:
            sys.path.insert(0, tools)
        import oauth_inspect  # noqa: PLC0415
        import oauth_scopes  # noqa: PLC0415

        return oauth_scopes, oauth_inspect

    def _oauth_start_sync(self) -> None:
        """Inspect accounts/scopes in a background thread (never blocks the UI)."""
        if getattr(self, "_oauth_syncing", False):
            return
        if getattr(self, "_shutdown_done", False):
            return
        self._oauth_syncing = True
        if not self._oauth_accounts:
            self._oauth_ready = False
        self._oauth_error = ""
        try:
            self._refresh_oauth_texts()
        except Exception:  # noqa: BLE001
            pass
        threading.Thread(target=self._oauth_sync_worker, daemon=True).start()

    def _oauth_sync_worker(self) -> None:
        reports: list[dict] = []
        err = ""
        try:
            _scopes, oi = self._oauth_modules()
            reports = oi.inspect_accounts()
        except Exception as exc:  # noqa: BLE001
            err = repr(exc)
            try:
                # Never touch Tk widgets from this worker thread: queue the log.
                self._q.put(("oauth_log", i18n.trf(
                    "[oauth] проверка разрешений недоступна: %s", exc)))
            except Exception:  # noqa: BLE001
                pass
        try:
            self._q.put(("oauth_report", {"reports": reports, "error": err}))
        except Exception:  # noqa: BLE001
            pass

    def _on_oauth_report(self, payload: dict) -> None:
        self._oauth_syncing = False
        if getattr(self, "_shutdown_done", False):
            return
        reports = payload.get("reports") or []
        self._oauth_error = payload.get("error") or ""
        self._oauth_accounts = reports
        self._oauth_ready = True
        nums = [int(r.get("n") or 0) for r in reports]
        current = getattr(self, "_oauth_sel_n", 0)
        if current not in nums:
            active = 0
            try:
                import colab_runtime as wc  # noqa: PLC0415
                active = int(wc.active_account() or 0)
            except Exception:  # noqa: BLE001
                active = 0
            if active in nums:
                current = active
            elif nums:
                current = nums[0]
            else:
                current = 0
            self._oauth_sel_n = current
        self._refresh_oauth_texts()
        # keep the plain accounts list (tokens only) in sync with pending markers too
        try:
            items = [{"n": r["n"], "email": r.get("email") or "", "ok": bool(r.get("has_token"))}
                     for r in reports if r.get("has_token")]
            if items and (self._accounts or {}).get("items") != items:
                self._accounts = {"items": items, "installed": True}
                self._render_accounts_label(items)
            # Always rebuild: reports also reveal pending/tokenless profiles that
            # belong in the Manage-account selector even when the token list did
            # not change.
            self._rebuild_accmgr_menu()
        except Exception:  # noqa: BLE001
            pass

    def _oauth_selected(self) -> dict | None:
        for r in self._oauth_accounts:
            if int(r.get("n") or 0) == int(getattr(self, "_oauth_sel_n", 0) or 0):
                return r
        return None

    def _oauth_label(self, r: dict) -> str:
        email = r.get("email") or i18n.t("install.accounts_email_none")
        label = "№%s — %s" % (r.get("n"), email)
        if r.get("pending"):
            label += " · " + i18n.tr("ожидает входа")
        elif r.get("has_token"):
            tokens = r.get("tokens") or []
            if tokens:
                label += " · " + i18n.tr("выдано: %s") % ", ".join(tokens)
        else:
            label += " · " + i18n.tr("не выполнен вход")
        return label

    def _apply_oauth_ui(self) -> None:
        """Apply language/state to the Google permissions section."""
        self._refresh_oauth_texts()

    def _refresh_oauth_texts(self) -> None:
        """Re-render all text of the Google permissions section (EN/RU live)."""
        try:
            scopes_mod, _oi = self._oauth_modules()
            req = scopes_mod.requested_scopes()
            req_txt = " · ".join(req)
        except Exception:  # noqa: BLE001
            req_txt = "openid · userinfo.email · colaboratory"
        try:
            self.oauth_req_lbl.configure(
                text=i18n.trf("Запрашиваем у Google (только Colab): %s — без Google Диска, "
                              "профиля и cloud-platform.", req_txt))
        except Exception:  # noqa: BLE001
            pass
        try:
            self.oauth_note_lbl.configure(text=i18n.tr(
                "Существующие аккаунты (от прежних версий или входа через colab-cli) хранят "
                "старые разрешения, включая Google Диск. Сокращение списка в приложении не "
                "меняет уже выданный Google доступ — нажмите «Переподключить Google (только "
                "Colab)»: старый доступ будет отозван, затем вход запросит только три "
                "разрешения Colab. Вручную: myaccount.google.com/permissions."))
        except Exception:  # noqa: BLE001
            pass
        # account selector values (keep the current selection if still present)
        reports = self._oauth_accounts or []
        try:
            labels = [self._oauth_label(r) for r in reports]
            if labels:
                self.oauth_acc_menu.configure(values=labels, state="normal")
                sel = self._oauth_selected()
                self.oauth_acc_menu.set(self._oauth_label(sel) if sel else labels[0])
            else:
                self.oauth_acc_menu.configure(values=["—"], state="disabled")
                self.oauth_acc_menu.set("—")
        except Exception:  # noqa: BLE001
            pass
        # granted scopes + warnings for the selected account
        try:
            self._render_oauth_granted()
        except Exception:  # noqa: BLE001
            pass
        try:
            can = bool(reports) and not self._oauth_busy
            self.btn_reconnect_oauth.configure(state=("normal" if can else "disabled"))
        except Exception:  # noqa: BLE001
            pass

    def _render_oauth_granted(self) -> None:
        if not self._oauth_ready:
            if self._oauth_error and not self._oauth_accounts:
                self.oauth_granted_lbl.configure(
                    text=i18n.tr("Выдано: неизвестно (проверка недоступна)"),
                    text_color=theme.WARN)
            else:
                self.oauth_granted_lbl.configure(
                    text=i18n.tr("Проверка разрешений…"), text_color=theme.DIM)
            self.oauth_warn_lbl.configure(text="")
            return
        if not self._oauth_accounts:
            if self._oauth_error:
                self.oauth_granted_lbl.configure(
                    text=i18n.tr("Выдано: неизвестно (проверка недоступна)"),
                    text_color=theme.WARN)
            else:
                self.oauth_granted_lbl.configure(
                    text=i18n.tr("Вход не выполнен — нажмите «Войти через Google…»."),
                    text_color=theme.WARN)
            self.oauth_warn_lbl.configure(text="")
            return
        rep = self._oauth_selected()
        if rep is None:
            self.oauth_granted_lbl.configure(text=i18n.tr("Проверка разрешений…"),
                                             text_color=theme.DIM)
            self.oauth_warn_lbl.configure(text="")
            return
        try:
            scopes_mod, _oi = self._oauth_modules()
        except Exception as exc:  # noqa: BLE001
            self.oauth_granted_lbl.configure(
                text=i18n.trf("Выдано: неизвестно (проверка недоступна)"), text_color=theme.WARN)
            self.oauth_warn_lbl.configure(text="")
            return
        email = rep.get("email") or i18n.t("install.accounts_email_none")
        if rep.get("pending"):
            self.oauth_granted_lbl.configure(
                text=i18n.tr("Выдано: — (старый доступ отозван)"), text_color=theme.WARN)
        elif not rep.get("has_token"):
            self.oauth_granted_lbl.configure(text=i18n.tr("Выдано: вход не выполнен"),
                                             text_color=theme.DIM)
        elif not rep.get("known"):
            self.oauth_granted_lbl.configure(
                text=i18n.trf("Выдано аккаунту №%d (%s): %s", rep.get("n"), email,
                              i18n.tr("неизвестно (в токене нет списка разрешений)")),
                text_color=theme.WARN)
        else:
            granted = " · ".join(scopes_mod.short_name(s) for s in (rep.get("scopes") or []))
            self.oauth_granted_lbl.configure(
                text=i18n.trf("Выдано аккаунту №%d (%s): %s", rep.get("n"), email, granted),
                text_color=theme.FG)
        # warning line: legacy Drive/profile/cloud scopes or anything outside Colab-only
        parts: list[str] = []
        colour = theme.FG
        if rep.get("pending"):
            parts.append(i18n.tr(
                "⚠ Старый доступ отозван, вход не завершён — нажмите «Переподключить Google "
                "(только Colab)»."))
            colour = theme.WARN
        elif rep.get("has_token"):
            try:
                legacy = scopes_mod.legacy_scopes(rep.get("scopes") or [])
                extra = scopes_mod.extra_scopes(rep.get("scopes") or [])
                missing = scopes_mod.missing_required(rep.get("scopes") or [])
            except Exception:  # noqa: BLE001
                legacy, extra, missing = [], [], []
            legacy_names = " · ".join(scopes_mod.short_name(s) for s in legacy)
            extra_names = " · ".join(scopes_mod.short_name(s) for s in extra)
            if legacy:
                parts.append(i18n.trf(
                    "⚠ Старые разрешения: %s — войдите снова, чтобы их отозвать.",
                    legacy_names))
                colour = theme.WARN
            elif extra:
                parts.append(i18n.trf(
                    "⚠ Другие лишние разрешения: %s — войдите снова, чтобы их отозвать.",
                    extra_names))
                colour = theme.WARN
            if missing:
                parts.append(i18n.trf("⚠ Нет обязательных разрешений: %s",
                                      " · ".join(scopes_mod.short_name(s) for s in missing)))
                colour = theme.WARN
            if not parts:
                if not rep.get("known"):
                    parts.append(i18n.tr("⚠ Список разрешений неизвестен — войдите снова."))
                    colour = theme.WARN
                elif rep.get("colab_only"):
                    parts.append(i18n.tr("✓ Только Colab — лишних разрешений нет"))
                    colour = theme.GOOD
                else:
                    parts.append(i18n.tr("⚠ Разрешения отличаются от Colab-only — войдите снова."))
                    colour = theme.WARN
        self.oauth_warn_lbl.configure(text="\n".join(parts), text_color=colour)

    def _on_oauth_account_selected(self, label: str) -> None:
        for r in self._oauth_accounts:
            try:
                if self._oauth_label(r) == label:
                    self._oauth_sel_n = int(r.get("n") or 0)
                    break
            except Exception:  # noqa: BLE001
                continue
        try:
            self._render_oauth_granted()
        except Exception:  # noqa: BLE001
            pass

    def _oauth_refresh_clicked(self) -> None:
        self._oauth_start_sync()

    def _oauth_pick_account(self) -> int:
        """Account number for the reconnect action (selected, else active, else next)."""
        n = int(getattr(self, "_oauth_sel_n", 0) or 0)
        if n:
            return n
        try:
            import colab_runtime as wc  # noqa: PLC0415
            active = int(wc.active_account() or 0)
            if active:
                return active
            nums = wc.account_numbers()
            if nums:
                return int(nums[0])
            return int(wc.next_account_number())
        except Exception:  # noqa: BLE001
            return 1

    def reconnect_google(self) -> None:
        """Revoke the account's old Google grant and sign in again (Colab only).

        Launches ``voice/tools/login_helper.py --revoke-old`` with the same
        hidden-console/streaming pattern as the Voice tab; the browser shows
        Google's consent screen for the three Colab scopes only.
        """
        if self._oauth_busy:
            return
        n = self._oauth_pick_account()
        try:
            _scopes, oi = self._oauth_modules()
            helper = oi.LOGIN_HELPER
            py = oi.login_python()
        except Exception as exc:  # noqa: BLE001
            self._append_log(i18n.trf("Не удалось запустить переподключение: %r", exc))
            self._set_status(i18n.trf("Не удалось запустить переподключение: %r", exc), theme.BAD)
            return
        if not os.path.isfile(helper):
            msg = i18n.trf("Не найден login_helper: %s", helper)
            self._append_log(msg)
            self._set_status(msg, theme.BAD)
            return
        if not py or not os.path.isfile(py):
            msg = i18n.tr("Не найден Python с colab-cli и google-auth (runtime/python).")
            self._append_log(msg)
            self._set_status(msg, theme.BAD)
            return
        port = 18765 + int(n)
        # Pass the resolved helper explicitly: ``login_command``'s default is
        # bound at import time, which would bypass ``oi.LOGIN_HELPER``.
        cmd = oi.login_command(py, n, port, revoke_old=True, wait=600, helper=helper)
        self._oauth_busy = True
        self._set_status(i18n.trf("Переподключение аккаунта №%d — откроется браузер…", n),
                         theme.WARN)
        self._append_log("=== " + i18n.trf("Переподключение Google (только Colab): аккаунт №%d", n) + " ===")
        self._append_log("[oauth] python: %s" % py)
        self._refresh_oauth_texts()

        def work():
            rc = -1
            proc = None
            try:
                proc = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0,
                    env=dict(os.environ, PYTHONIOENCODING="utf-8"), **_hidden_kwargs())
                self._reconnect_proc = proc
                opened = False
                for raw in iter(proc.stdout.readline, b""):
                    line = raw.decode("utf-8", "replace").rstrip()
                    if not line:
                        continue
                    if line.startswith("AUTH_URL: "):
                        url = line[len("AUTH_URL: "):].strip()
                        self._q.put(("oauth_log", i18n.tr("Открыл браузер: выберите "
                                                          "Google-аккаунт и разрешите доступ "
                                                          "(только Colab).")))
                        if not opened:
                            opened = True
                            try:
                                plat.open_url(url)
                            except Exception as exc:  # noqa: BLE001
                                self._q.put(("oauth_log", i18n.trf(
                                    "Не удалось открыть браузер: %r — откройте ссылку вручную",
                                    exc) + " " + url))
                        continue
                    if line.startswith(("SCOPES:", "REVOKE_OLD:", "OLD_SCOPES:", "OLD_TOKEN_DROPPED",
                                        "TOKEN_SAVED", "LOGIN_OK:", "LOGIN_ERROR:", "LOGIN_TIMEOUT",
                                        "REDIRECT:")):
                        self._q.put(("oauth_log", i18n.external(line)))
                    else:
                        self._q.put(("oauth_log", i18n.external(line)))
                rc = proc.wait()
            except Exception as exc:  # noqa: BLE001
                self._q.put(("oauth_log", i18n.trf("Не удалось запустить переподключение: %r",
                                                   exc)))
            finally:
                self._reconnect_proc = None
                self._q.put(("oauth_done", {"n": n, "rc": rc}))

        self._reconnect_thread = threading.Thread(target=work, daemon=True)
        self._reconnect_thread.start()

    def _on_oauth_done(self, payload: dict) -> None:
        n = int(payload.get("n") or 0)
        rc = int(payload.get("rc") if payload.get("rc") is not None else -1)
        self._oauth_busy = False
        if rc == 0:
            self._set_status(i18n.trf(
                "Аккаунт №%d переподключён — запрошены только разрешения Colab.", n),
                theme.GOOD)
            self._append_log(i18n.trf(
                "Аккаунт №%d переподключён — запрошены только разрешения Colab.", n))
        elif rc == 6:
            msg = i18n.tr("Не удалось отозвать старый доступ Google — текущий токен сохранён и "
                          "продолжает работать.")
            self._set_status(msg, theme.BAD)
            self._append_log(msg)
        elif rc == 2:
            self._set_status(i18n.tr("Переподключение не завершено — время ожидания истекло."),
                             theme.WARN)
        else:
            msg = i18n.trf("Переподключение не завершено (код %d) — можно повторить.", rc)
            self._set_status(msg, theme.WARN)
            self._append_log(msg)
        self._oauth_start_sync()
        try:
            self.refresh()
        except Exception:  # noqa: BLE001
            pass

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
            self._rebuild_accmgr_menu()
        except Exception as exc:  # noqa: BLE001
            self.accounts_lbl.configure(
                text=i18n.t("install.accounts_read_failed", exc), text_color=theme.BAD)

    # ------------------------------------------------- account management (v1.3.0)
    def _accmgr_modules(self):
        """Lazily import account_admin/colab_runtime from voice/tools (headless-safe)."""
        tools = os.path.join(paths.VOICE_DIR, "tools")
        if tools not in sys.path:
            sys.path.insert(0, tools)
        if paths.VOICE_DIR not in sys.path:
            sys.path.insert(0, paths.VOICE_DIR)
        import account_admin  # noqa: PLC0415
        import colab_runtime as wc  # noqa: PLC0415

        return account_admin, wc

    def _accmgr_items(self) -> list[dict]:
        """Accounts shown by the Manage-account row.

        The OAuth inspection report is authoritative (it also lists pending and
        tokenless profiles, e.g. a revoked account or one awaiting sign-in);
        before that report arrives fall back to the token-only account list.
        """
        try:
            oauth = getattr(self, "_oauth_accounts", None) or []
            if oauth:
                return [{"n": int(r.get("n") or 0),
                         "email": r.get("email") or "",
                         "has_token": bool(r.get("has_token")),
                         "pending": bool(r.get("pending"))} for r in oauth]
        except Exception:  # noqa: BLE001
            pass
        return list((self._accounts or {}).get("items") or [])

    def _rebuild_accmgr_menu(self) -> None:
        """Refresh the account selector of the Manage-account row."""
        try:
            items = self._accmgr_items()
            active = 0
            try:
                import colab_runtime as wc  # noqa: PLC0415
                active = int(wc.active_account() or 0)
            except Exception:  # noqa: BLE001
                active = 0
            nums = [int(a.get("n") or 0) for a in items if a.get("n")]
            if not nums:
                self._accmgr_labels = []
                self.accmgr_menu.configure(values=["—"], state="disabled")
                self.accmgr_menu.set("—")
                self._accmgr_n = 0
            else:
                labels = []
                for a in items:
                    email = a.get("email") or i18n.t("install.accounts_email_none")
                    suffix = ""
                    if a.get("pending") and not a.get("has_token"):
                        suffix = " · " + i18n.tr("ожидает входа")
                    labels.append("№%s — %s%s%s" % (a.get("n"), email, suffix,
                                                    " ★" if int(a.get("n") or 0) == active else ""))
                self._accmgr_labels = labels
                self.accmgr_menu.configure(values=labels, state="normal")
                sel_idx = 0
                for i, a in enumerate(items):
                    if int(a.get("n") or 0) == self._accmgr_n:
                        sel_idx = i
                        break
                if not any(int(a.get("n") or 0) == self._accmgr_n for a in items):
                    for i, a in enumerate(items):
                        if int(a.get("n") or 0) == active:
                            sel_idx = i
                            break
                    self._accmgr_n = int(items[sel_idx].get("n") or 0)
                self.accmgr_menu.set(labels[sel_idx])
            self._update_accmgr_buttons()
        except Exception:  # noqa: BLE001
            pass

    def _on_accmgr_selected(self, label: str) -> None:
        labels = getattr(self, "_accmgr_labels", []) or []
        items = self._accmgr_items()
        if label in labels:
            idx = labels.index(label)
            if 0 <= idx < len(items):
                self._accmgr_n = int(items[idx].get("n") or 0)
        self._update_accmgr_buttons()

    def _accmgr_selected_label(self) -> str:
        for a in self._accmgr_items():
            if int(a.get("n") or 0) == self._accmgr_n:
                return "%s (%s)" % (a.get("email") or i18n.t("install.accounts_email_none"),
                                    "№%d" % self._accmgr_n)
        return "№%d" % self._accmgr_n

    def _update_accmgr_buttons(self) -> None:
        can = bool(self._accmgr_n) and not self._accmgr_busy
        for b in (getattr(self, "btn_acc_revoke", None), getattr(self, "btn_acc_remove", None)):
            if b is not None:
                try:
                    b.configure(state=("normal" if can else "disabled"))
                except Exception:  # noqa: BLE001
                    pass

    def revoke_selected_account(self) -> None:
        """Revoke the selected account's Google grant and clear its local token."""
        if self._accmgr_busy:
            return
        n = int(self._accmgr_n or 0)
        if not n:
            self._set_status_key("install.accmgr.need_select", theme.WARN)
            return
        self._set_status_key("install.accmgr.revoking", theme.FG, n=n)
        self._append_log(i18n.t("install.accmgr.revoking", n=n))
        self._run_accmgr_task("revoke", n)

    def remove_selected_account(self) -> None:
        """Delete the selected local account profile (after confirmation)."""
        if self._accmgr_busy:
            return
        n = int(self._accmgr_n or 0)
        if not n:
            self._set_status_key("install.accmgr.need_select", theme.WARN)
            return
        email = ""
        for a in (self._accounts or {}).get("items") or []:
            if int(a.get("n") or 0) == n:
                email = a.get("email") or ""
                break
        try:
            ok = messagebox.askyesno(
                i18n.t("install.accmgr.remove_confirm_title"),
                i18n.t("install.accmgr.remove_confirm", n=n, email=email or "—"),
                parent=self.winfo_toplevel(),
            )
        except Exception:  # noqa: BLE001
            ok = False
        if not ok:
            return
        self._set_status_key("install.accmgr.removing", theme.FG, n=n)
        self._append_log(i18n.t("install.accmgr.removing", n=n))
        self._run_accmgr_task("remove", n)

    def _run_accmgr_task(self, action: str, n: int) -> None:
        self._accmgr_busy = True
        self._update_accmgr_buttons()
        self._q_put("accmgr_busy", True)

        def work() -> None:
            res: dict = {}
            err = ""
            try:
                admin, _wc = self._accmgr_modules()
                fn = admin.revoke_access if action == "revoke" else admin.remove_account
                res = fn(n) or {}
                if not isinstance(res, dict):
                    res = {"ok": bool(res)}
            except Exception as exc:  # noqa: BLE001
                import traceback
                err = "%s: %s" % (type(exc).__name__, exc)
                res = {"ok": False, "error": err}
            self._q_put("accmgr_done", {"action": action, "n": n, "res": res})

        threading.Thread(target=work, daemon=True).start()

    def _on_accmgr_done(self, payload: dict) -> None:
        self._accmgr_busy = False
        action = payload.get("action") or ""
        n = int(payload.get("n") or 0)
        res = payload.get("res") or {}
        ok = bool(res.get("ok"))
        if action == "revoke":
            if ok:
                if res.get("revoked"):
                    self._set_status(i18n.t("install.accmgr.revoke_ok", n=n), theme.GOOD)
                    self._append_log(i18n.t("install.accmgr.revoke_ok", n=n))
                else:
                    self._set_status(i18n.t("install.accmgr.revoke_none", n=n), theme.WARN)
                    self._append_log(i18n.t("install.accmgr.revoke_none", n=n))
            else:
                detail = str(res.get("detail") or res.get("error") or "")
                self._set_status(i18n.t("install.accmgr.revoke_fail", n=n, detail=detail), theme.BAD)
                self._append_log(i18n.t("install.accmgr.revoke_fail", n=n, detail=detail))
        else:
            if ok:
                if res.get("revoke_ok") is False or res.get("revoke_error"):
                    detail = str(res.get("revoke_error") or "n/a")
                    self._set_status(i18n.t("install.accmgr.remove_ok_revoke_failed",
                                            n=n, detail=detail), theme.WARN)
                    self._append_log(i18n.t("install.accmgr.remove_ok_revoke_failed",
                                            n=n, detail=detail))
                else:
                    self._set_status(i18n.t("install.accmgr.remove_ok", n=n), theme.GOOD)
                    self._append_log(i18n.t("install.accmgr.remove_ok", n=n))
                self._accmgr_n = 0
            else:
                err = str(res.get("error") or res.get("detail") or "")
                self._set_status(i18n.t("install.accmgr.remove_fail", n=n, error=err), theme.BAD)
                self._append_log(i18n.t("install.accmgr.remove_fail", n=n, error=err))
        self.refresh()

    # ------------------------------------------------- updates (v1.3.0)
    def _upd_module(self):
        import vl.updater as upd  # noqa: PLC0415
        return upd

    def _upd_release_url(self) -> str:
        try:
            return self._upd_module().release_page(self._upd_info or None)
        except Exception:  # noqa: BLE001
            return "https://github.com/AkitaFI/VirtualLive/releases/latest"

    def _on_upd_auto_toggled(self) -> None:
        try:
            enabled = bool(self.upd_auto_var.get())
            self._upd_module().set_auto_check(enabled)
            self._append_log(i18n.t("install.update.auto") + (": ON" if enabled else ": OFF"))
        except Exception as exc:  # noqa: BLE001
            self._append_log("updates: %r" % (exc,))

    def _maybe_auto_check_updates(self) -> None:
        """Startup: run the check only when enabled and due (once per 24 h)."""
        if getattr(self, "_shutdown_done", False):
            return
        try:
            upd = self._upd_module()
            if not upd.auto_check_enabled():
                # Auto-check is off: do not surprise the user with an old cached
                # "update available" notice on tab open; "Check now" still works.
                return
            if not upd.should_auto_check() or getattr(self, "_upd_info", None):
                if not self._upd_info:
                    cached = upd.cached_update()
                    if cached:
                        self._upd_info = cached
                        self._apply_update_ui()
                return
            self._upd_info = upd.cached_update() or {}
            self._apply_update_ui()
            threading.Thread(target=self._upd_check_worker, args=(True, True),
                             daemon=True).start()
        except Exception:  # noqa: BLE001
            pass

    def check_updates_now(self) -> None:
        if self._upd_busy:
            return
        self._upd_busy = True
        self._apply_update_ui()
        threading.Thread(target=self._upd_check_worker, args=(False, False),
                         daemon=True).start()

    def _upd_check_worker(self, auto: bool, startup: bool = False) -> None:
        info: dict = {}
        try:
            upd = self._upd_module()
            info = upd.check_for_update(force=not auto) if not startup else upd.auto_check_startup(force=False)
            if not info and auto:
                info = upd.cached_update()
        except Exception as exc:  # noqa: BLE001
            info = {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
        self._q_put("upd_report", {"info": info, "auto": auto, "startup": startup})

    def _on_upd_report(self, payload: dict) -> None:
        info = payload.get("info") or {}
        auto = bool(payload.get("auto"))
        if auto:
            self._upd_busy = False
        else:
            self._upd_busy = False
        self._upd_info = info if isinstance(info, dict) else {}
        self._apply_update_ui()
        if self._upd_info.get("ok"):
            if self._upd_info.get("has_update"):
                v = self._upd_info.get("latest") or "?"
                self._set_status(i18n.t("install.update.available", version=v), theme.WARN)
                self._append_log(i18n.t("install.update.available", version=v))
            elif not auto or not self._upd_info.get("cached"):
                self._set_status(i18n.t("install.update.up_to_date"), theme.GOOD)
        else:
            err = str(self._upd_info.get("error") or "")
            if not auto:
                self._set_status(i18n.t("install.update.failed", error=err), theme.WARN)
            self._append_log("updates: " + i18n.t("install.update.failed", error=err or "?"))

    def _apply_update_ui(self) -> None:
        """Render the Updates card from ``self._upd_info`` / busy state."""
        info = self._upd_info or {}
        busy = bool(self._upd_busy)
        try:
            self.upd_cur_lbl.configure(
                text=i18n.t("install.update.current", version=paths.APP_VERSION))
        except Exception:  # noqa: BLE001
            pass
        state_txt, state_col = "", theme.DIM
        notes = ""
        has_update = bool(info.get("has_update")) and bool(info.get("latest"))
        if busy:
            state_txt = i18n.t("install.update.checking")
            state_col = theme.FG
        elif info.get("ok"):
            if has_update:
                state_txt = i18n.t("install.update.available", version=info.get("latest"))
                state_col = theme.WARN
                body = str(info.get("body") or "").strip()
                if body:
                    first = " ".join(body.split())
                    notes = i18n.t("install.update.notes", notes=(first[:420] + ("…" if len(first) > 420 else "")))
            else:
                state_txt = i18n.t("install.update.up_to_date")
                state_col = theme.GOOD
        elif info.get("error"):
            state_txt = i18n.t("install.update.offline")
            state_col = theme.WARN
        try:
            self.upd_state_lbl.configure(text=state_txt, text_color=state_col)
        except Exception:  # noqa: BLE001
            pass
        try:
            self.upd_notes_lbl.configure(text=notes)
        except Exception:  # noqa: BLE001
            pass
        try:
            self.btn_upd_check.configure(state=("disabled" if busy else "normal"))
        except Exception:  # noqa: BLE001
            pass
        try:
            if has_update and not busy:
                self.btn_upd_install.configure(
                    state="normal",
                    text=i18n.t("install.update.download", version=info.get("latest") or ""))
            else:
                self.btn_upd_install.configure(state="disabled")
        except Exception:  # noqa: BLE001
            pass

    def download_and_install_update(self) -> None:
        """Download the new installer (SHA-256 verified), then start it."""
        if self._upd_busy:
            return
        info = self._upd_info or {}
        if not (info.get("has_update") and info.get("latest")):
            self._set_status_key("install.update.up_to_date", theme.GOOD)
            return
        self._upd_busy = True
        self._apply_update_ui()
        self._cancel = threading.Event()
        self._set_busy(True)
        self._reset_progress(i18n.t("install.update.downloading", version=info.get("latest") or ""))
        self._set_status(i18n.t("install.update.downloading", version=info.get("latest") or ""),
                         theme.FG)
        self._append_log(i18n.t("install.update.downloading", version=info.get("latest") or ""))

        def progress(done, total):
            self._q_put("progress", (done, total))

        def work() -> None:
            upd = self._upd_module()
            res = upd.download_update(info, progress=progress, cancel=self._cancel.is_set,
                                      log=lambda m: self._q_put("log", m))
            self._q_put("upd_downloaded", res)

        threading.Thread(target=work, daemon=True).start()

    def _on_upd_downloaded(self, res: dict) -> None:
        self._upd_busy = False
        self._set_busy(False)
        self._prog["active"] = False
        try:
            self.progress.stop_pulse()
            self.progress.set(1.0 if res.get("ok") else 0.0)
            self.progress_lbl.configure(text="")
        except Exception:  # noqa: BLE001
            pass
        if not res.get("ok"):
            err = str(res.get("error") or "?")
            self._set_status(i18n.t("install.update.failed", error=err), theme.BAD)
            self._append_log(i18n.t("install.update.failed", error=err))
            self._apply_update_ui()
            return
        self._apply_update_ui()
        try:
            upd = self._upd_module()
            ver = str((self._upd_info or {}).get("latest") or res.get("version") or "")
            if not sys.platform.startswith("win"):
                self._set_status(i18n.t("install.update.manual_hint", path=res.get("path", "")),
                                 theme.GOOD)
                self._append_log(i18n.t("install.update.manual_hint", path=res.get("path", "")))
                return
            self._set_status(i18n.t("install.update.launching"), theme.GOOD)
            self._append_log(i18n.t("install.update.launching"))
            out = upd.apply_update(res.get("path", ""))
            if not out.get("ok"):
                self._set_status(i18n.t("install.update.failed", error=out.get("error", "")), theme.BAD)
                self._append_log(i18n.t("install.update.failed", error=out.get("error", "")))
                return
            self._append_log(i18n.t("install.update.done", version=ver))
            self._set_status(i18n.t("install.update.done", version=ver), theme.GOOD)
            # Close the app so the installer can replace its files.  The setup
            # keeps voices/accounts/models (see VirtualLive.iss).
            top = None
            try:
                top = self.winfo_toplevel()
            except Exception:  # noqa: BLE001
                top = None
            # Alternatively route through the tab when the shell app is not the
            # top-level window (e.g. embedded/test roots): the tab's own
            # shutdown must still run before the window closes.
            if top is not None:
                try:
                    close = getattr(top, "_on_close", None)
                    self._upd_close_fn = close if callable(close) else None
                    if callable(close):
                        self.after(1500, self._upd_close_app)
                    else:
                        self.after(1500, top.destroy)
                except Exception:  # noqa: BLE001
                    pass
        except Exception as exc:  # noqa: BLE001
            self._set_status(i18n.t("install.update.failed", error="%r" % (exc,)), theme.BAD)
            self._append_log(i18n.t("install.update.failed", error="%r" % (exc,)))


    # ---------------------------------------------------------------- lifecycle
    def _upd_close_app(self) -> None:
        """Close the app after starting the Windows update installer.

        The shell's ``_on_close`` is looked up at fire time so a patched/test
        close hook is honoured; if the tab is embedded in a plain window, its
        own ``shutdown()`` still runs before closing.
        """
        try:
            top = self.winfo_toplevel()
        except Exception:  # noqa: BLE001
            top = None
        fn = getattr(self, "_upd_close_fn", None)
        if not callable(fn) or top is None:
            fn = getattr(top, "_on_close", None) if top is not None else None
        if callable(fn):
            try:
                fn()
                return
            except Exception:  # noqa: BLE001
                pass
        try:
            self.shutdown()
        except Exception:  # noqa: BLE001
            pass
        if top is not None:
            try:
                top.destroy()
            except Exception:  # noqa: BLE001
                pass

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
        # Stop a pending reconnect browser-login helper started from this tab.
        proc = getattr(self, "_reconnect_proc", None)
        if proc is not None:
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
            self._reconnect_proc = None


__all__ = ["InstallTab"]
