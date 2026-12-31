# -*- coding: utf-8 -*-
"""Вкладка «Установка» VirtualLive.

Здесь пользователь ставит всё, что нужно для работы, не выходя из приложения:
виртуальный аудиокабель (VB-Cable / BlackHole / PipeWire), базовые модели
голоса, модели замены лиц, голоса и вход в свой Google-аккаунт для Colab.

В сборку не входят ключи, аккаунты, голоса и модели — всё скачивается по
кнопке из официальных источников / GitHub Releases проекта.
"""
from __future__ import annotations

import os
import queue
import subprocess
import sys
import threading
import time
import traceback
from tkinter import filedialog, messagebox
from typing import Callable, Optional

import customtkinter as ctk

from . import catalog, drivers, installer, paths, plat

# Палитра оболочки VirtualLive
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
VIOLET = "#7c3aed"

FONT = "Segoe UI"


def _font(size: int = 12, weight: str = "normal") -> ctk.CTkFont:
    return ctk.CTkFont(family=FONT, size=size, weight=weight)


class InstallTab(ctk.CTkFrame):
    """Вкладка установки. Встраивается в окно VirtualLive (vl/shell.py)."""

    def __init__(self, master, *, on_add_account: Optional[Callable[[], None]] = None,
                 on_voices_changed: Optional[Callable[[], None]] = None,
                 switch_cb: Optional[Callable[[str], None]] = None):
        super().__init__(master, fg_color=BG)
        self.on_add_account = on_add_account
        self.on_voices_changed = on_voices_changed
        self.switch_cb = switch_cb
        self._q: "queue.Queue[tuple]" = queue.Queue()
        self._busy = False
        self._cancel = threading.Event()
        self._state: dict = {}
        self._last_report: dict = {}
        self._build()
        self.after(100, self._poll)
        self.after(150, self.refresh)

    # ------------------------------------------------------------------ UI
    def _build(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=1)

        scroll = ctk.CTkScrollableFrame(self, fg_color=BG, scrollbar_button_color=BORDER,
                                        scrollbar_button_hover_color="#3a4150")
        scroll.grid(row=0, column=0, sticky="nsew", padx=(4, 4), pady=(0, 0))
        scroll.grid_columnconfigure(0, weight=1)
        self._scroll = scroll

        # ---------------- header ----------------
        head = ctk.CTkFrame(scroll, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", padx=14, pady=(6, 10))
        head.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(head, text="Установка и настройка", text_color=FG,
                     font=_font(22, "bold")).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(head, text="Драйверы, модели, голоса и вход в Colab — всё в одном месте. "
                                "Сборка не содержит личных данных: аккаунты и голоса вы добавляете сами.",
                     text_color=DIM, font=_font(12), justify="left", anchor="w",
                     wraplength=900).grid(row=1, column=0, sticky="w", pady=(2, 0))
        self.summary_lbl = ctk.CTkLabel(head, text="проверяю окружение…", text_color=DIM,
                                        font=_font(12, "bold"), anchor="e")
        self.summary_lbl.grid(row=0, column=1, rowspan=2, sticky="e", padx=(12, 0))

        # progress + status line
        bar = ctk.CTkFrame(scroll, fg_color=CARD, corner_radius=14, border_width=1,
                           border_color=BORDER)
        bar.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 10))
        bar.grid_columnconfigure(0, weight=1)
        self.status_lbl = ctk.CTkLabel(bar, text="Готово. Выберите действие ниже.", text_color=FG,
                                       font=_font(12, "bold"), anchor="w")
        self.status_lbl.grid(row=0, column=0, sticky="w", padx=14, pady=(10, 4))
        self.progress = ctk.CTkProgressBar(bar, height=10, corner_radius=6,
                                           progress_color=ACCENT, fg_color=CARD2)
        self.progress.set(0)
        self.progress.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 10))
        self._progress_row = 1

        # ---------------- cards ----------------
        self._env_card = self._make_card(scroll, 2, "ШАГ 1 · ПРОВЕРКА ОКРУЖЕНИЯ",
                                         "Что уже установлено и чего не хватает")
        self._drv_card = self._make_card(scroll, 3, "ШАГ 2 · ВИРТУАЛЬНЫЙ АУДИОКАБЕЛЬ",
                                         "Чтобы игра/Discord слышали изменённый голос")
        self._mdl_card = self._make_card(scroll, 4, "ШАГ 3 · МОДЕЛИ",
                                         "Базовые модели голоса и модели замены лиц")
        self._voice_card = self._make_card(scroll, 5, "ШАГ 4 · ГОЛОСА",
                                           "Установленные голоса и каталог для скачивания")
        self._acc_card = self._make_card(scroll, 6, "ШАГ 5 · GOOGLE-АККАУНТ ДЛЯ COLAB",
                                         "Свой аккаунт Google для бесплатного GPU T4")
        self._about_card = self._make_card(scroll, 8, "О ПРОГРАММЕ", "")

        # env card: rows are rebuilt on refresh
        self.env_box = ctk.CTkFrame(self._env_card, fg_color="transparent")
        self.env_box.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 6))
        self.env_box.grid_columnconfigure(0, weight=1)
        self.btn_refresh = ctk.CTkButton(self._env_card, text="↻  Обновить проверку", width=190,
                                         height=34, fg_color=CARD2, hover_color="#2a2f3a",
                                         text_color=FG, command=self.refresh)
        self.btn_refresh.grid(row=2, column=0, sticky="w", padx=14, pady=(2, 12))

        # driver card
        self.drv_title = ctk.CTkLabel(self._drv_card, text=self._driver_title(), text_color=FG,
                                      font=_font(13, "bold"), anchor="w")
        self.drv_title.grid(row=1, column=0, sticky="w", padx=14, pady=(0, 2))
        self.drv_desc = ctk.CTkLabel(self._drv_card, text=self._driver_desc(), text_color=DIM,
                                     font=_font(11), justify="left", anchor="w",
                                     wraplength=880)
        self.drv_desc.grid(row=2, column=0, sticky="w", padx=14, pady=(0, 6))
        drow = ctk.CTkFrame(self._drv_card, fg_color="transparent")
        drow.grid(row=3, column=0, sticky="w", padx=14, pady=(0, 12))
        self.btn_driver = ctk.CTkButton(drow, text=self._driver_btn_text(), height=36, width=270,
                                        corner_radius=10, fg_color=ACCENT,
                                        hover_color=ACCENT_HOVER,
                                        font=_font(12, "bold"),
                                        command=self.install_driver)
        self.btn_driver.pack(side="left")
        self.drv_state = ctk.CTkLabel(drow, text="проверяю…", text_color=DIM, font=_font(11))
        self.drv_state.pack(side="left", padx=(12, 0))

        # models card
        mrow = ctk.CTkFrame(self._mdl_card, fg_color="transparent")
        mrow.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 12))
        mrow.grid_columnconfigure(0, weight=1)
        self.btn_base = ctk.CTkButton(mrow, text="⬇  Базовые модели голоса (~280 МБ)", height=36,
                                      width=320, corner_radius=10, fg_color=CARD2,
                                      hover_color="#2a2f3a", text_color=FG,
                                      font=_font(12, "bold"), command=self.install_base_models)
        self.btn_base.grid(row=0, column=0, sticky="w", pady=(0, 6))
        self.base_state = ctk.CTkLabel(mrow, text="проверяю…", text_color=DIM, font=_font(11),
                                       anchor="w", justify="left")
        self.base_state.grid(row=1, column=0, sticky="w", pady=(0, 10))

        frow = ctk.CTkFrame(mrow, fg_color="transparent")
        frow.grid(row=2, column=0, sticky="ew")
        frow.grid_columnconfigure(0, weight=1)
        self.btn_fs = ctk.CTkButton(frow, text="⬇  Модели замены лиц (~1.2 ГБ)", height=36,
                                    width=320, corner_radius=10, fg_color=CARD2,
                                    hover_color="#2a2f3a", text_color=FG,
                                    font=_font(12, "bold"), command=self.install_fs_models)
        self.btn_fs.grid(row=0, column=0, sticky="w")
        self.enh_var = ctk.BooleanVar(value=True)
        self.enh_sw = ctk.CTkSwitch(frow, text="Улучшение лица (GFPGAN, +366 МБ)",
                                    variable=self.enh_var, text_color=DIM,
                                    progress_color=ACCENT, font=_font(11))
        self.enh_sw.grid(row=1, column=0, sticky="w", pady=(4, 0))
        self.fs_state = ctk.CTkLabel(mrow, text="проверяю…", text_color=DIM, font=_font(11),
                                     anchor="w", justify="left")
        self.fs_state.grid(row=3, column=0, sticky="w", pady=(6, 0))
        self.btn_fs_all = ctk.CTkButton(mrow, text="⬇  Скачать всё нужное", height=36,
                                        width=320, corner_radius=10, fg_color=VIOLET,
                                        hover_color="#6d28d9", text_color="white",
                                        font=_font(12, "bold"),
                                        command=self.install_everything)
        self.btn_fs_all.grid(row=4, column=0, sticky="w", pady=(10, 0))

        # voices card
        vrow = ctk.CTkFrame(self._voice_card, fg_color="transparent")
        vrow.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 10))
        vrow.grid_columnconfigure(0, weight=1)
        self.voices_lbl = ctk.CTkLabel(vrow, text="проверяю…", text_color=FG, font=_font(12),
                                       anchor="w", justify="left", wraplength=860)
        self.voices_lbl.grid(row=0, column=0, sticky="w", pady=(0, 6))
        self.catalog_box = ctk.CTkFrame(vrow, fg_color="transparent")
        self.catalog_box.grid(row=1, column=0, sticky="ew", pady=(0, 6))
        self.catalog_box.grid_columnconfigure(0, weight=1)
        btns = ctk.CTkFrame(vrow, fg_color="transparent")
        btns.grid(row=2, column=0, sticky="w", pady=(4, 0))
        ctk.CTkButton(btns, text="📂  Добавить голос из файла (.zip / папка)", height=34,
                      width=300, corner_radius=10, fg_color=CARD2, hover_color="#2a2f3a",
                      text_color=FG, font=_font(12), command=self.add_voice_file).pack(side="left")
        ctk.CTkButton(btns, text="🔗  Добавить по ссылке", height=34, width=200,
                      corner_radius=10, fg_color=CARD2, hover_color="#2a2f3a",
                      text_color=FG, font=_font(12), command=self.add_voice_url).pack(side="left", padx=(8, 0))
        ctk.CTkButton(btns, text="🎙  Создать свой голос", height=34, width=200,
                      corner_radius=10, fg_color=CARD2, hover_color="#2a2f3a",
                      text_color=FG, font=_font(12),
                      command=lambda: self._switch("voice")).pack(side="left", padx=(8, 0))
        self.voice_hint = ctk.CTkLabel(vrow, text="Скачанные и добавленные голоса сразу появляются "
                                                  "во вкладке «Голос». Если библиотека пуста — "
                                                  "скачайте демо-голос или создайте свой.",
                                       text_color=DIM, font=_font(11), anchor="w", justify="left",
                                       wraplength=860)
        self.voice_hint.grid(row=3, column=0, sticky="w", pady=(8, 0))

        # accounts card
        arow = ctk.CTkFrame(self._acc_card, fg_color="transparent")
        arow.grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 12))
        arow.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(arow, text="Аккаунты не входят в сборку и не публикуются. Вы входите в свой "
                                "Google-аккаунт — токен сохраняется только на этом компьютере, "
                                "в отдельном профиле аккаунта. Нужен хотя бы один аккаунт с "
                                "доступом к Colab (бесплатный T4).",
                     text_color=DIM, font=_font(11), justify="left", anchor="w",
                     wraplength=860).grid(row=0, column=0, sticky="w", pady=(0, 6))
        self.accounts_lbl = ctk.CTkLabel(arow, text="проверяю…", text_color=FG, font=_font(12),
                                         anchor="w", justify="left", wraplength=860)
        self.accounts_lbl.grid(row=1, column=0, sticky="w", pady=(0, 8))
        abtns = ctk.CTkFrame(arow, fg_color="transparent")
        abtns.grid(row=2, column=0, sticky="w")
        self.btn_add_acc = ctk.CTkButton(abtns, text="➕  Войти через Google…", height=36,
                                         width=240, corner_radius=10, fg_color=ACCENT,
                                         hover_color=ACCENT_HOVER, font=_font(12, "bold"),
                                         command=self.add_account)
        self.btn_add_acc.pack(side="left")
        ctk.CTkButton(abtns, text="↻  Обновить список", height=36, width=170, corner_radius=10,
                      fg_color=CARD2, hover_color="#2a2f3a", text_color=FG,
                      font=_font(12), command=self.refresh_accounts).pack(side="left", padx=(8, 0))
        self.btn_colab = ctk.CTkButton(abtns, text="Открыть Google Colab ↗", height=36, width=200,
                                       corner_radius=10, fg_color=CARD2, hover_color="#2a2f3a",
                                       text_color=FG, font=_font(12),
                                       command=lambda: plat.open_url("https://colab.research.google.com/"))
        self.btn_colab.pack(side="left", padx=(8, 0))

        # about card
        self.about_lbl = ctk.CTkLabel(
            self._about_card,
            text=("VirtualLive %s — открытый проект (GPL-3.0). Голос: RVC v2 (ONNX), Colab T4 или "
                  "локальная GPU. Замена лиц: InsightFace inswapper + DLC-совместимый вид. "
                  "Репозиторий: %s" % (paths.APP_VERSION, paths.APP_URL)),
            text_color=DIM, font=_font(11), justify="left", anchor="w", wraplength=860)
        self.about_lbl.grid(row=1, column=0, sticky="w", padx=14, pady=(0, 6))
        arow2 = ctk.CTkFrame(self._about_card, fg_color="transparent")
        arow2.grid(row=2, column=0, sticky="w", padx=14, pady=(0, 12))
        for text, cmd in (
            ("Открыть папку приложения", lambda: self._open_dir(paths.ROOT)),
            ("Открыть папку голосов", lambda: self._open_dir(paths.VOICES_DIR)),
            ("Открыть папку моделей", lambda: self._open_dir(paths.FS_MODELS_DIR)),
            ("Открыть логи", lambda: self._open_dir(paths.LOGS_DIR)),
            ("GitHub проекта ↗", lambda: plat.open_url(paths.APP_URL)),
        ):
            ctk.CTkButton(arow2, text=text, height=32, corner_radius=9, fg_color=CARD2,
                          hover_color="#2a2f3a", text_color=FG, font=_font(11),
                          command=cmd).pack(side="left", padx=(0, 8))

        # log
        log_card = ctk.CTkFrame(scroll, fg_color=CARD, corner_radius=14, border_width=1,
                                border_color=BORDER)
        log_card.grid(row=9, column=0, sticky="ew", padx=14, pady=(0, 14))
        log_card.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(log_card, text="ЖУРНАЛ УСТАНОВКИ", text_color=DIM,
                     font=_font(11, "bold")).grid(row=0, column=0, sticky="w", padx=14, pady=(10, 4))
        self.log = ctk.CTkTextbox(log_card, fg_color="#0a0c10", text_color="#cfd6e2",
                                  font=ctk.CTkFont(family="Consolas", size=11),
                                  corner_radius=10, wrap="word", border_width=0, height=170)
        self.log.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 12))
        self.log.configure(state="disabled")

    def _make_card(self, parent, row: int, title: str, subtitle: str = "") -> ctk.CTkFrame:
        card = ctk.CTkFrame(parent, fg_color=CARD, corner_radius=14, border_width=1,
                            border_color=BORDER)
        card.grid(row=row, column=0, sticky="ew", padx=14, pady=(0, 10))
        card.grid_columnconfigure(0, weight=1)
        head = ctk.CTkFrame(card, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 4))
        head.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(head, text=title, text_color=ACCENT, font=_font(11, "bold"),
                     anchor="w").grid(row=0, column=0, sticky="w")
        if subtitle:
            ctk.CTkLabel(head, text=subtitle, text_color=DIM, font=_font(11),
                         anchor="w").grid(row=1, column=0, sticky="w", pady=(1, 0))
        return card

    # ---------------------------------------------------------------- helpers
    def _driver_title(self) -> str:
        if plat.IS_WIN:
            return "VB-Audio Virtual Cable (Windows)"
        if plat.IS_MAC:
            return "BlackHole 2ch (macOS)"
        return "Виртуальный кабель PipeWire/PulseAudio (Linux)"

    def _driver_desc(self) -> str:
        if plat.IS_WIN:
            return ("VirtualLive отправляет изменённый голос в виртуальный кабель, а игра/Discord "
                    "берут звук из него. Установщик VirtualLive не включает VB-Cable в себя — "
                    "кнопка скачивает официальный пакет с vb-audio.com (donationware) и запускает "
                    "установщик автора. После установки драйвера нужна перезагрузка Windows.")
        if plat.IS_MAC:
            return ("VirtualLive отправляет изменённый голос в BlackHole 2ch, а игра/Discord берут "
                    "звук из него. Кнопка скачивает официальный BlackHole 2ch с existential.audio "
                    "и устанавливает его (потребуется пароль администратора).")
        return ("VirtualLive отправляет изменённый голос в виртуальное устройство "
                "«VirtualLive_Cable», а игра/Discord берут звук из него (Monitor). Создаётся "
                "конфигом PipeWire/PulseAudio в вашем профиле — root-права не нужны.")

    def _driver_btn_text(self) -> str:
        if plat.IS_WIN:
            return "⬇  Установить VB-Cable"
        if plat.IS_MAC:
            return "⬇  Установить BlackHole 2ch"
        return "⬇  Создать виртуальный кабель"

    def _open_dir(self, path: str) -> None:
        try:
            os.makedirs(path, exist_ok=True)
            plat.open_path(path)
        except Exception as exc:  # noqa: BLE001
            self._set_status("Не удалось открыть папку: %s" % exc, BAD)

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
                    done, total = payload
                    if total:
                        self.progress.set(max(0.0, min(1.0, done / float(total))))
                    else:
                        self.progress.set(0.0)
                elif kind == "status":
                    text, color = payload
                    self._set_status(text, color)
                elif kind == "report":
                    self._apply_report(payload)
                elif kind == "done":
                    self._on_task_done(payload)
        except queue.Empty:
            pass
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

    def _set_status(self, text: str, color: str = FG) -> None:
        try:
            self.status_lbl.configure(text=text, text_color=color)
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

    def _run_task(self, title: str, fn, on_done: Optional[Callable[[dict], None]] = None) -> None:
        if self._busy:
            self._set_status("Дождитесь завершения текущей операции.", WARN)
            return
        self._cancel = threading.Event()
        self._set_busy(True)
        self.progress.set(0.0)
        self._set_status(title + "…", ACCENT)
        self._append_log("=== " + title + " ===")

        def progress(done, total):
            self._q_put("progress", (done, total))

        def log(msg):
            self._q_put("log", str(msg))

        def work():
            res: dict
            try:
                res = fn(progress=progress, log=log, cancel=self._cancel.is_set)
                if not isinstance(res, dict):
                    res = {"ok": bool(res)}
            except Exception as exc:  # noqa: BLE001
                res = {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
                log(traceback.format_exc(limit=4))
            self._q_put("done", {"title": title, "res": res, "cb": on_done})

        threading.Thread(target=work, daemon=True).start()

    def _on_task_done(self, payload: dict) -> None:
        title = payload["title"]
        res = payload["res"] or {}
        cb = payload.get("cb")
        self._set_busy(False)
        self.progress.set(1.0 if res.get("ok") else 0.0)
        if res.get("ok"):
            msg = res.get("message") or (title + " — готово")
            self._set_status(msg, GOOD)
            self._append_log("OK: " + msg)
            if res.get("needs_reboot"):
                self._ask_reboot()
        else:
            err = res.get("error") or (title + " — ошибка")
            self._set_status(err, BAD)
            self._append_log("ОШИБКА: " + err)
            if res.get("message"):
                self._append_log("Подсказка: " + str(res["message"]))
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
                "Драйвер виртуального кабеля установлен.\n\n"
                "Чтобы Windows его активировала, нужна перезагрузка.\n"
                "Перезагрузить компьютер сейчас?",
                parent=self.winfo_toplevel(),
            )
        except Exception:  # noqa: BLE001
            yes = False
        if yes:
            try:
                subprocess.Popen(["shutdown", "/r", "/t", "8", "/c",
                                  "VirtualLive: перезагрузка для активации VB-Cable"])
                self._append_log("Перезагрузка запланирована через 8 секунд.")
            except Exception as exc:  # noqa: BLE001
                self._append_log("Не удалось перезагрузить: %r" % (exc,))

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
        # summary
        cable = rep.get("cable", {})
        base = rep.get("base_models", {})
        fs = rep.get("fs_models", {})
        voices = rep.get("voices", {})
        accs = rep.get("accounts", {})
        all_ready = bool(cable.get("installed") and base.get("installed")
                         and fs.get("installed") and voices.get("installed"))
        if all_ready:
            self.summary_lbl.configure(text="✓ Всё готово к работе", text_color=GOOD)
        else:
            left = []
            if not cable.get("installed"):
                left.append("кабель")
            if not base.get("installed"):
                left.append("базовые модели")
            if not fs.get("installed"):
                left.append("модели замены лиц")
            if not voices.get("installed"):
                left.append("голос")
            self.summary_lbl.configure(text="Осталось: " + ", ".join(left), text_color=WARN)

        # env rows
        for w in self.env_box.winfo_children():
            w.destroy()
        rows = [
            ("Виртуальный аудиокабель",
             bool(cable.get("installed")),
             ((cable.get("output") or cable.get("input") or "") +
              (" — установлен" if cable.get("installed") else " — не установлен"))),
            ("Базовые модели голоса (RVC)",
             bool(base.get("installed")),
             ("установлены" if base.get("installed") else "не установлены: " + ", ".join(base.get("missing") or []))),
            ("Модели замены лиц",
             bool(fs.get("installed")),
             ("установлены" if fs.get("installed") else
              "не хватает: " + ", ".join([k for k, ok in (("inswapper", fs.get("inswapper")),
                                                          ("buffalo_l", fs.get("buffalo")),
                                                          ("gfpgan", fs.get("enhancer"))) if not ok]))),
            ("Голоса", bool(voices.get("installed")),
             ("%d шт., по умолчанию: %s" % (voices.get("count", 0), voices.get("default") or "—")
              if voices.get("installed") else "библиотека пуста")),
            ("Google-аккаунты для Colab", bool(accs.get("installed")),
             ("%d аккаунт(ов)" % accs.get("count", 0) if accs.get("installed") else "не добавлены")),
            ("SSH-ключ для туннеля Colab", bool(rep.get("ssh_key")),
             "есть" if rep.get("ssh_key") else "будет создан автоматически при первом запуске"),
            ("Colab CLI", bool(rep.get("colab_cli")),
             ("встроен" if rep.get("colab_cli") else "не найден")),
        ]
        for i, (name, ok, detail) in enumerate(rows):
            line = ctk.CTkFrame(self.env_box, fg_color="transparent")
            line.grid(row=i, column=0, sticky="ew", pady=2)
            line.grid_columnconfigure(1, weight=1)
            ctk.CTkLabel(line, text=("✓" if ok else "○"), text_color=(GOOD if ok else WARN),
                         font=_font(13, "bold"), width=24,
                         anchor="w").grid(row=0, column=0, sticky="w")
            ctk.CTkLabel(line, text=name, text_color=FG, font=_font(12), anchor="w",
                         width=280).grid(row=0, column=1, sticky="w")
            ctk.CTkLabel(line, text=detail, text_color=DIM, font=_font(11), anchor="w",
                         justify="left", wraplength=520).grid(row=0, column=2, sticky="w")

        # driver
        self.drv_state.configure(
            text=("установлен: " + (cable.get("output") or cable.get("input") or "да"))
            if cable.get("installed") else "не установлен",
            text_color=GOOD if cable.get("installed") else WARN,
        )
        self.btn_driver.configure(text=("✓  Кабель установлен" if cable.get("installed")
                                        else self._driver_btn_text()),
                                  state=("normal" if not self._busy else "disabled"))

        # models
        self.base_state.configure(
            text=("✓ Установлены в " + base.get("dir", "")) if base.get("installed")
            else ("Не установлены (нужны: %s)" % ", ".join(base.get("missing") or [])),
            text_color=GOOD if base.get("installed") else WARN)
        self.btn_base.configure(text=("✓  Базовые модели установлены" if base.get("installed")
                                      else "⬇  Базовые модели голоса (~280 МБ)"))
        fs_bits = []
        fs_bits.append("inswapper ✓" if fs.get("inswapper") else "inswapper ✗")
        fs_bits.append("buffalo_l ✓" if fs.get("buffalo") else "buffalo_l ✗")
        fs_bits.append("GFPGAN ✓" if fs.get("enhancer") else "GFPGAN (опционально) ✗")
        self.fs_state.configure(
            text=("✓ " if fs.get("installed") else "") + " · ".join(fs_bits) + "  ·  " + fs.get("dir", ""),
            text_color=GOOD if fs.get("installed") else WARN)

        # voices
        items = voices.get("items") or []
        if items:
            lines = []
            for v in items[:12]:
                bits = []
                if v.get("register"):
                    bits.append(str(v["register"]))
                if v.get("epochs"):
                    bits.append("%s эп." % v["epochs"])
                lines.append("• %s%s" % (v.get("name") or v.get("id"),
                                         (" (" + ", ".join(bits) + ")") if bits else ""))
            self.voices_lbl.configure(text="Установлены:\n" + "\n".join(lines),
                                      text_color=FG)
        else:
            self.voices_lbl.configure(text="Голоса пока не установлены.", text_color=WARN)
        self._rebuild_catalog()
        self._apply_accounts(accs)

    def _apply_accounts(self, accs: dict) -> None:
        items = accs.get("items") or []
        if items:
            lines = []
            try:
                import colab_runtime as wc  # noqa: PLC0415
                active = wc.active_account()
            except Exception:  # noqa: BLE001
                active = 0
            for a in items:
                mark = " ★" if a.get("n") == active else ""
                lines.append("• №%s — %s%s" % (a.get("n"), a.get("email") or "email не указан", mark))
            self.accounts_lbl.configure(text="Подключено: %d\n%s" % (len(items), "\n".join(lines)),
                                        text_color=FG)
        else:
            self.accounts_lbl.configure(text="Аккаунты не добавлены. Нажмите «Войти через Google…» — "
                                             "откроется браузер, войдите в свой аккаунт и разрешите доступ.",
                                        text_color=WARN)

    def _rebuild_catalog(self) -> None:
        for w in self.catalog_box.winfo_children():
            w.destroy()
        try:
            cat = catalog.voice_catalog()
        except Exception:  # noqa: BLE001
            cat = []
        present = {v.get("id") for v in (self._last_report.get("voices", {}).get("items") or [])}
        row = 0
        for entry in cat:
            eid = entry.get("id") or ""
            line = ctk.CTkFrame(self.catalog_box, fg_color=CARD2, corner_radius=10)
            line.grid(row=row, column=0, sticky="ew", pady=(0, 6))
            line.grid_columnconfigure(0, weight=1)
            row += 1
            ctk.CTkLabel(line, text=entry.get("name") or eid, text_color=FG,
                         font=_font(12, "bold"), anchor="w").grid(row=0, column=0, sticky="w",
                                                                  padx=12, pady=(8, 0))
            ctk.CTkLabel(line, text=entry.get("description") or "", text_color=DIM,
                         font=_font(11), anchor="w", justify="left",
                         wraplength=640).grid(row=1, column=0, sticky="w", padx=12, pady=(1, 8))
            already = eid in present
            btn = ctk.CTkButton(line, text=("✓ Установлен" if already else "⬇ Скачать"),
                                width=150, height=32, corner_radius=9,
                                fg_color=(CARD if already else ACCENT),
                                hover_color=("#232733" if already else ACCENT_HOVER),
                                text_color=(DIM if already else "white"), font=_font(11, "bold"),
                                state=("disabled" if already else "normal"),
                                command=lambda e=entry: self.install_voice(e))
            btn.grid(row=0, column=1, rowspan=2, sticky="e", padx=12, pady=8)

    # ---------------------------------------------------------------- actions
    def install_driver(self) -> None:
        if drivers.virtual_cable_installed():
            self._set_status("Виртуальный кабель уже установлен.", GOOD)
            self.refresh()
            return
        self._run_task("Установка виртуального кабеля", drivers.install_virtual_cable,
                       on_done=lambda _r: self.refresh())

    def install_base_models(self) -> None:
        self._run_task("Загрузка базовых моделей голоса", installer.install_base_models,
                       on_done=lambda _r: self.refresh())

    def install_fs_models(self) -> None:
        enh = bool(self.enh_var.get())
        self._run_task("Загрузка моделей замены лиц",
                       lambda **kw: installer.install_fs_models(include_enhancer=enh, **kw),
                       on_done=lambda _r: self.refresh())

    def install_everything(self) -> None:
        def fn(progress=None, log=None, cancel=None):
            steps = []
            if not paths.base_models_ready():
                steps.append(("Базовые модели голоса", installer.install_base_models))
            fs = paths.fs_models_state()
            if not (fs.get("inswapper") and fs.get("buffalo")):
                enh = bool(self.enh_var.get())
                steps.append(("Модели замены лиц",
                              lambda **kw: installer.install_fs_models(include_enhancer=enh, **kw)))
            if not steps:
                return {"ok": True, "message": "Модели уже установлены."}
            errors = []
            for title, f in steps:
                if log:
                    log("--- " + title + " ---")
                r = f(progress=progress, log=log, cancel=cancel)
                if not r.get("ok"):
                    errors.append("%s: %s" % (title, r.get("error") or "ошибка"))
                    if r.get("error") and "отмен" in str(r.get("error")).lower():
                        break
            if errors:
                return {"ok": False, "error": "; ".join(errors)}
            return {"ok": True, "message": "Модели установлены."}
        self._run_task("Загрузка моделей", fn, on_done=lambda _r: self.refresh())

    def install_voice(self, entry: dict) -> None:
        self._run_task("Установка голоса «%s»" % (entry.get("name") or entry.get("id")),
                       lambda **kw: installer.install_voice_from_catalog(entry, **kw),
                       on_done=self._voice_done)

    def _voice_done(self, res: dict) -> None:
        self.refresh()
        if res.get("ok"):
            self._notify_voices_changed()
            if self.switch_cb:
                self._set_status("Голос установлен. Откройте вкладку «Голос», чтобы выбрать его.",
                                 GOOD)

    def _notify_voices_changed(self) -> None:
        if self.on_voices_changed:
            try:
                self.on_voices_changed()
            except Exception:  # noqa: BLE001
                pass

    def add_voice_file(self) -> None:
        try:
            path = filedialog.askopenfilename(
                title="Выберите архив голоса (.zip / .mimivoice)",
                filetypes=[("Архив голоса", "*.zip *.mimivoice"), ("Все файлы", "*.*")],
                parent=self.winfo_toplevel(),
            )
        except Exception:  # noqa: BLE001
            path = ""
        if not path:
            return
        name = os.path.splitext(os.path.basename(path))[0]
        self._run_task("Импорт голоса из файла",
                       lambda **kw: installer.install_voice_from_file(path, name=name, log=kw.get("log")),
                       on_done=self._voice_done)

    def add_voice_url(self) -> None:
        try:
            from tkinter import simpledialog
            url = simpledialog.askstring(
                "Голос по ссылке",
                "Вставьте прямую ссылку на .zip с голосом (Mimicore / RVC export):",
                parent=self.winfo_toplevel(),
            )
        except Exception:  # noqa: BLE001
            url = None
        if not url:
            return
        url = url.strip()
        if not url.lower().startswith(("http://", "https://")):
            messagebox.showerror("VirtualLive", "Ссылка должна начинаться с http:// или https://",
                                 parent=self.winfo_toplevel())
            return
        self._run_task("Загрузка голоса по ссылке",
                       lambda **kw: installer.install_voice_from_url(url, **kw),
                       on_done=self._voice_done)

    def add_account(self) -> None:
        if self.on_add_account:
            try:
                self.on_add_account()
                return
            except Exception as exc:  # noqa: BLE001
                self._append_log("Не удалось запустить вход: %r" % (exc,))
        # Fallback: use VoiceTab's login flow if available in the shell.
        try:
            top = self.winfo_toplevel()
            voice_tab = getattr(top, "voice_tab", None)
            if voice_tab is not None and hasattr(voice_tab, "add_account"):
                voice_tab.add_account()
                return
        except Exception:  # noqa: BLE001
            pass
        self._set_status("Вход в Google доступен на вкладке «Голос» — нажмите «Добавить Google-аккаунт».",
                         WARN)

    def refresh_accounts(self) -> None:
        try:
            if paths.VOICE_DIR not in sys.path:
                sys.path.insert(0, paths.VOICE_DIR)
            import colab_runtime as wc  # noqa: PLC0415
            self._apply_accounts({"items": wc.list_accounts(), "installed": bool(wc.list_accounts())})
        except Exception as exc:  # noqa: BLE001
            self.accounts_lbl.configure(text="Не удалось прочитать список аккаунтов: %r" % (exc,),
                                        text_color=BAD)

    # ---------------------------------------------------------------- lifecycle
    def shutdown(self) -> None:
        self._cancel.set()


__all__ = ["InstallTab"]
