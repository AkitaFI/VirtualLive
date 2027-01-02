# -*- coding: utf-8 -*-
"""VirtualLive localisation (English default, Russian one click away).

Two complementary APIs are provided:

* :func:`t` — key based, with a translation table ``TEXTS`` (used by the shell
  and the install tab, which were written against this API);
* :func:`tr` — Russian-literal based: ``tr("Голос")`` returns Russian in RU
  mode and the English translation from ``RU_EN`` in EN mode (used by the
  voice / face-swap tabs and dialogs).  Unknown literals fall back to the
  original Russian text, so a missing translation can never crash the UI.

Language choice is persisted in ``cache/ui_settings.json`` (``{"language":
"en"}``), defaulting to **English** on first run.  ``VL_LANG=en|ru`` and
``VL_UI_SETTINGS=/path/to/ui_settings.json`` override it for tests.

The module has no Tk dependency at import time (headless-safe); the only Tk
helper is :func:`retranslate_tree`, which is only called with real widgets.
"""
from __future__ import annotations

import json
import os
import sys
import threading

DEFAULT_LANGUAGE = "en"
LANGUAGES = ("en", "ru")
LANGUAGE_LABELS = {"en": "EN", "ru": "РУ"}

_LOCK = threading.RLock()
_LANG = DEFAULT_LANGUAGE
_LISTENERS: list = []
_SETTINGS_FILENAME = "ui_settings.json"


# --------------------------------------------------------------------------- #
# settings path / persistence
# --------------------------------------------------------------------------- #
def settings_path() -> str:
    """Path of the UI settings JSON (``cache/ui_settings.json`` by default)."""
    override = (os.environ.get("VL_UI_SETTINGS") or "").strip()
    if override:
        return os.path.abspath(os.path.expanduser(override))
    cache = (os.environ.get("VL_CACHE_DIR") or "").strip()
    if cache:
        return os.path.join(os.path.abspath(os.path.expanduser(cache)), _SETTINGS_FILENAME)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, "cache", _SETTINGS_FILENAME)


def _read_settings() -> dict:
    try:
        with open(settings_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _write_settings(data: dict) -> None:
    path = settings_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = "%s.%d.tmp" % (path, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001
        pass


def _normalize_lang(value) -> str | None:
    if value is None:
        return None
    v = str(value).strip().lower()
    if v in ("ru", "rus", "russian", "рус", "русский", "ru-ru", "ru_ru"):
        return "ru"
    if v in ("en", "eng", "english", "англ", "en-us", "en_us", "en-gb"):
        return "en"
    return None


def load_language() -> str:
    """Effective language: env override -> saved choice -> English default."""
    env = _normalize_lang(os.environ.get("VL_LANG"))
    if env:
        return env
    saved = _normalize_lang(_read_settings().get("language"))
    return saved or DEFAULT_LANGUAGE


def current_language() -> str:
    """Language currently used for rendering (loaded lazily on first call)."""
    global _LANG
    with _LOCK:
        if _LANG is None:
            _LANG = load_language()
        return _LANG


def set_language(lang: str, *, persist: bool = True, notify: bool = True) -> str:
    """Switch language live and (by default) persist the choice.

    Returns the effective language (``'en'`` or ``'ru'``).  Listeners added
    with :func:`on_change` are called after the switch so UIs can retranslate.
    """
    global _LANG
    norm = _normalize_lang(lang) or DEFAULT_LANGUAGE
    with _LOCK:
        _LANG = norm
        if persist:
            data = _read_settings()
            data["language"] = norm
            _write_settings(data)
        listeners = list(_LISTENERS)
    if notify:
        for cb in listeners:
            try:
                cb(norm)
            except Exception:  # noqa: BLE001
                pass
    return norm


def toggle_language() -> str:
    """Switch EN <-> RU and persist."""
    return set_language("ru" if current_language() == "en" else "en")


def on_change(callback) -> None:
    """Register a callback ``cb(lang)`` invoked after :func:`set_language`."""
    with _LOCK:
        if callback not in _LISTENERS:
            _LISTENERS.append(callback)


def off_change(callback) -> None:
    with _LOCK:
        try:
            _LISTENERS.remove(callback)
        except ValueError:
            pass


def _reset_for_tests(lang: str | None = None) -> None:
    """Test helper: forget cached language (and optionally set one)."""
    global _LANG
    with _LOCK:
        _LANG = _normalize_lang(lang) if lang is not None else None
        _LISTENERS.clear()


# --------------------------------------------------------------------------- #
# Key-based table (shell + install tab)
# --------------------------------------------------------------------------- #
TEXTS: dict[str, tuple[str, str]] = {
    # key: (english, russian)
    "app.tagline": ("voice + face swap", "голос + замена лиц"),
    "nav.sections": ("SECTIONS", "РАЗДЕЛЫ"),
    "nav.voice": ("Voice", "Голос"),
    "nav.faceswap": ("Face swap", "Замена лиц"),
    "nav.install": ("Install", "Установка"),
    "nav.voice.sub": ("Real-time voice changer", "Замена голоса в реальном времени"),
    "nav.faceswap.sub": ("Photos, video and webcam", "Фото, видео и веб-камера"),
    "nav.install.sub": ("Drivers, models, voices, Colab sign-in", "Драйверы, модели, голоса, вход в Colab"),
    "nav.language": ("Language", "Язык"),
    "status.ready": ("ready", "готово"),
    "shell.github": ("Project GitHub ↗", "GitHub проекта ↗"),
    "shell.update_available": ("update {version} available", "доступно обновление {version}"),
    "shell.login_start_failed": ("Could not start sign-in: %s", "Не удалось начать вход: %s"),
    "shell.tab_failed": ("Could not open the “{name}” section", "Не удалось открыть раздел «{name}»"),
    "shell.retry": ("Retry", "Повторить"),
    "shell.voice_running": ("Voice is running", "Голос работает"),
    "shell.tab_running": ("{tab} is running", "{tab} работает"),
    "shell.task_done": ("Done", "Готово"),

    # --- install tab ---
    "install.title": ("Install & setup", "Установка и настройка"),
    "install.subtitle": (
        "Drivers, models, voices and Colab sign-in — all in one place. "
        "The build contains no personal data: you add accounts and voices yourself.",
        "Драйверы, модели, голоса и вход в Colab — всё в одном месте. "
        "Сборка не содержит личных данных: аккаунты и голоса вы добавляете сами.",
    ),
    "install.checking_env": ("checking environment…", "проверяю окружение…"),
    "install.ready_hint": ("Ready. Pick an action below.", "Готово. Выберите действие ниже."),
    "install.step1": ("STEP 1 · ENVIRONMENT CHECK", "ШАГ 1 · ПРОВЕРКА ОКРУЖЕНИЯ"),
    "install.step1.sub": ("What is already installed and what is missing", "Что уже установлено и чего не хватает"),
    "install.step2": ("STEP 2 · VIRTUAL AUDIO CABLE", "ШАГ 2 · ВИРТУАЛЬНЫЙ АУДИОКАБЕЛЬ"),
    "install.step2.sub": ("So games / Discord hear the changed voice", "Чтобы игра/Discord слышали изменённый голос"),
    "install.step3": ("STEP 3 · MODELS", "ШАГ 3 · МОДЕЛИ"),
    "install.step3.sub": ("Base voice models and face-swap models", "Базовые модели голоса и модели замены лиц"),
    "install.step4": ("STEP 4 · VOICES", "ШАГ 4 · ГОЛОСА"),
    "install.step4.sub": ("Installed voices and the download catalog", "Установленные голоса и каталог для скачивания"),
    "install.step5": ("STEP 5 · GOOGLE ACCOUNT FOR COLAB", "ШАГ 5 · GOOGLE-АККАУНТ ДЛЯ COLAB"),
    "install.step5.sub": ("Your own Google account for a free T4 GPU", "Свой аккаунт Google для бесплатного GPU T4"),
    "install.about": ("ABOUT", "О ПРОГРАММЕ"),
    "install.refresh_check": ("↻  Re-check", "↻  Обновить проверку"),
    "install.refreshing": ("↻  Checking…", "↻  Проверяю…"),
    "install.checking": ("checking…", "проверяю…"),
    "install.base_models_btn": ("⬇  Base voice models (~280 MB)", "⬇  Базовые модели голоса (~280 МБ)"),
    "install.base_models_btn_done": ("✓  Base models installed", "✓  Базовые модели установлены"),
    "install.fs_models_btn": ("⬇  Face-swap models (~1.2 GB)", "⬇  Модели замены лиц (~1.2 ГБ)"),
    "install.enhancer": ("Face enhancement (GFPGAN, +366 MB)", "Улучшение лица (GFPGAN, +366 МБ)"),
    "install.download_all": ("⬇  Download everything needed", "⬇  Скачать всё нужное"),
    "install.voice_from_file": ("📂  Add voice from file (.zip / folder)", "📂  Добавить голос из файла (.zip / папка)"),
    "install.voice_by_url": ("🔗  Add by link", "🔗  Добавить по ссылке"),
    "install.voice_create": ("🎙  Create your own voice", "🎙  Создать свой голос"),
    "install.voice_hint": (
        "Downloaded and added voices appear in the Voice tab right away. "
        "If the library is empty, download the demo voice or create your own.",
        "Скачанные и добавленные голоса сразу появляются во вкладке «Голос». "
        "Если библиотека пуста — скачайте демо-голос или создайте свой.",
    ),
    "install.accounts_note": (
        "Accounts are not part of the build and are never published. You sign in with your own "
        "Google account — the token is stored only on this computer, in a separate account profile. "
        "You need at least one account with Colab access (free T4).",
        "Аккаунты не входят в сборку и не публикуются. Вы входите в свой Google-аккаунт — "
        "токен сохраняется только на этом компьютере, в отдельном профиле аккаунта. Нужен хотя бы "
        "один аккаунт с доступом к Colab (бесплатный T4).",
    ),
    "install.sign_in_google": ("➕  Sign in with Google…", "➕  Войти через Google…"),
    "install.refresh_list": ("↻  Refresh list", "↻  Обновить список"),
    "install.open_colab": ("Open Google Colab ↗", "Открыть Google Colab ↗"),
    "install.about_text": (
        "VirtualLive {version} — open-source project (AGPL-3.0, includes vendored Deep-Live-Cam 2.2). "
        "Voice: RVC v2 (ONNX), Colab T4 or local GPU. Face swap: Deep-Live-Cam pipeline "
        "(InsightFace inswapper + buffalo_l). Repository: {url}",
        "VirtualLive {version} — открытый проект (AGPL-3.0, включает вендоренный Deep-Live-Cam 2.2). "
        "Голос: RVC v2 (ONNX), Colab T4 или локальная GPU. Замена лиц: пайплайн Deep-Live-Cam "
        "(InsightFace inswapper + buffalo_l). Репозиторий: {url}",
    ),
    "install.about_disclaimer": (
        "No data collection: there is no telemetry, analytics or crash reporting — the maintainers "
        "receive nothing. The app is provided “as is”, without warranty (AGPL-3.0 §15–16). "
        "You are solely responsible for how you use it and for what you create or process "
        "(consent, copyright, platform rules and the law); the maintainers accept no liability. "
        "See PRIVACY.md / NOTICE.md in the app folder.",
        "Сбор данных отсутствует: нет телеметрии, аналитики и отправки отчётов о падениях — "
        "сопровождающие ничего не получают. Приложение предоставляется «как есть», без гарантий "
        "(AGPL-3.0 §15–16). Вы сами отвечаете за использование и за то, что создаёте или "
        "обрабатываете (согласие людей, авторские права, правила платформ и закон); "
        "сопровождающие ответственности не несут. См. PRIVACY.md / NOTICE.md в папке приложения.",
    ),
    "install.report_bug": ("🐞  Report a bug / idea…", "🐞  Сообщить об ошибке / идею…"),
    "install.report_security": ("🔐  Security policy (private report)", "🔐  Безопасность (приватный отчёт)"),
    "install.report_privacy": ("📄  Privacy & data", "📄  Приватность и данные"),
    "install.open_notice": ("📜  License & notices", "📜  Лицензия и уведомления"),
    "install.open_app_dir": ("Open app folder", "Открыть папку приложения"),
    "install.open_voices_dir": ("Open voices folder", "Открыть папку голосов"),
    "install.open_models_dir": ("Open models folder", "Открыть папку моделей"),
    "install.open_logs": ("Open logs", "Открыть логи"),
    # --- updates card (v1.3.0) ---
    "install.step.updates": ("UPDATES", "ОБНОВЛЕНИЯ"),
    "install.step.updates.sub": ("Check for a new version; nothing is installed without your click",
                                 "Проверка новой версии; ничего не ставится без вашего нажатия"),
    "install.update.current": ("Installed version: {version}", "Установленная версия: {version}"),
    "install.update.auto": ("Check for updates automatically (once a day)",
                            "Проверять обновления автоматически (раз в сутки)"),
    "install.update.check": ("↻  Check now", "↻  Проверить обновления"),
    "install.update.checking": ("Checking for updates…", "Проверяю обновления…"),
    "install.update.up_to_date": ("✓ You have the latest version.", "✓ У вас последняя версия."),
    "install.update.available": ("New version {version} is available.", "Доступна новая версия {version}."),
    "install.update.notes": ("What's new: {notes}", "Что нового: {notes}"),
    "install.update.download": ("⬇  Download & install {version}", "⬇  Скачать и установить {version}"),
    "install.update.downloading": ("Downloading the update {version}…", "Скачиваю обновление {version}…"),
    "install.update.verifying": ("Verifying the downloaded update (SHA-256)…",
                                 "Проверяю скачанное обновление (SHA-256)…"),
    "install.update.launching": ("Starting the installer — VirtualLive will close. The app files are updated; "
                                 "voices, accounts and models are kept.",
                                 "Запускаю установщик — VirtualLive закроется. Файлы приложения обновятся, "
                                 "голоса, аккаунты и модели сохранятся."),
    "install.update.done": ("The update {version} is ready — follow the installer window.",
                            "Обновление {version} готово — следуйте окну установщика."),
    "install.update.failed": ("Could not check for updates: {error}",
                              "Не удалось проверить обновления: {error}"),
    "install.update.offline": ("Could not check for updates (offline or GitHub unavailable). You can retry later "
                               "or download from the release page.",
                               "Не удалось проверить обновления (нет сети или GitHub недоступен). Можно повторить "
                               "позже или скачать со страницы релизов."),
    "install.update.release_page": ("Open the release page ↗", "Открыть страницу релизов ↗"),
    "install.update.manual_note": ("On Linux and macOS the update is downloaded manually from the release page; "
                                   "voices, accounts and models are preserved by the installer/updater scripts.",
                                   "В Linux и macOS обновление скачивается вручную со страницы релизов; "
                                   "голоса, аккаунты и модели сохраняются установщиком/скриптом обновления."),
    "install.update.assign": ("Update", "Обновление"),
    "install.update.manual_hint": ("Downloaded: {path}. Run the installer / replace the app from the archive — "
                                   "your data stays in the app folder.",
                                   "Скачано: {path}. Запустите установщик / замените приложение из архива — "
                                   "данные останутся в папке приложения."),
    "install.update.last_checked": ("Last checked: {when}", "Последняя проверка: {when}"),
    # --- account management (v1.3.0) ---
    "install.accmgr.title": ("Manage Google account", "Управление Google-аккаунтом"),
    "install.accmgr.note": ("Remove a Google account from this PC or revoke its Google access. "
                            "Revoking clears the local token and the Google grant; the profile folder stays "
                            "until you remove the account. Voices, models and settings are not touched.",
                            "Удалить Google-аккаунт с этого ПК или отозвать его доступ в Google. "
                            "Отзыв очищает локальный токен и доступ Google; папка профиля остаётся, пока вы "
                            "не удалите аккаунт. Голоса, модели и настройки не затрагиваются."),
    "install.accmgr.selector": ("Account", "Аккаунт"),
    "install.accmgr.revoke": ("Revoke Google access", "Отозвать доступ Google"),
    "install.accmgr.remove": ("Remove account", "Удалить аккаунт"),
    "install.accmgr.revoking": ("Revoking Google access for account #{n}…", "Отзываю доступ Google у аккаунта №{n}…"),
    "install.accmgr.removing": ("Removing account #{n}…", "Удаляю аккаунт №{n}…"),
    "install.accmgr.revoke_ok": ("Google access revoked for account #{n}. Its token was cleared — sign in again "
                                 "to use this account.", "Доступ Google для аккаунта №{n} отозван. Токен очищен — "
                                 "войдите снова, чтобы использовать этот аккаунт."),
    "install.accmgr.revoke_none": ("Account #{n} had no token — nothing to revoke.", "У аккаунта №{n} нет токена — отзывать нечего."),
    "install.accmgr.revoke_fail": ("Could not revoke Google access for account #{n}: {detail}",
                                   "Не удалось отозвать доступ Google у аккаунта №{n}: {detail}"),
    "install.accmgr.remove_confirm_title": ("Remove account", "Удалить аккаунт"),
    "install.accmgr.remove_confirm": ("Remove account #{n} ({email})?\n\nIts Google access will be revoked (best effort) "
                                      "and the local profile voice/accounts/account{n} will be deleted. Voices, models and "
                                      "settings are not affected. This cannot be undone.",
                                      "Удалить аккаунт №{n} ({email})?\n\nЕго доступ Google будет отозван (по возможности), "
                                      "а локальный профиль voice/accounts/account{n} удалён. Голоса, модели и настройки "
                                      "не затрагиваются. Отменить это нельзя."),
    "install.accmgr.remove_ok": ("Account #{n} removed.", "Аккаунт №{n} удалён."),
    "install.accmgr.remove_ok_revoke_failed": ("Account #{n} removed, but its Google grant could not be revoked "
                                               "({detail}). Revoke it manually at myaccount.google.com/permissions.",
                                               "Аккаунт №{n} удалён, но доступ Google отозвать не удалось ({detail}). "
                                               "Отзовите вручную на myaccount.google.com/permissions."),
    "install.accmgr.remove_fail": ("Could not remove account #{n}: {error}", "Не удалось удалить аккаунт №{n}: {error}"),
    "install.accmgr.no_accounts": ("No Google accounts to manage.", "Нет Google-аккаунтов для управления."),
    "install.accmgr.need_select": ("Select an account first.", "Сначала выберите аккаунт."),
    "install.accmgr.manual_revoke": ("Manual revoke: myaccount.google.com/permissions", "Вручную: myaccount.google.com/permissions"),
    "install.install_log": ("INSTALL LOG", "ЖУРНАЛ УСТАНОВКИ"),
    "install.all_ready": ("✓ Everything is ready", "✓ Всё готово к работе"),
    "install.left": ("Left: {items}", "Осталось: {items}"),
    "install.left.cable": ("audio cable", "кабель"),
    "install.left.base": ("base models", "базовые модели"),
    "install.left.fs": ("face-swap models", "модели замены лиц"),
    "install.left.voices": ("voices", "голоса"),
    "install.left.voice": ("voice", "голос"),
    "install.env.cable": ("Virtual audio cable", "Виртуальный аудиокабель"),
    "install.env.base": ("Base voice models (RVC)", "Базовые модели голоса (RVC)"),
    "install.env.fs": ("Face-swap models", "Модели замены лиц"),
    "install.env.voices": ("Voices", "Голоса"),
    "install.env.accounts": ("Google accounts for Colab", "Google-аккаунты для Colab"),
    "install.env.ssh": ("SSH key for the Colab tunnel", "SSH-ключ для туннеля Colab"),
    "install.env.colab": ("Colab CLI", "Colab CLI"),
    "install.env.installed": ("installed", "установлен"),
    "install.env.not_installed": ("not installed", "не установлен"),
    "install.env.base_installed": ("installed", "установлены"),
    "install.env.base_missing": ("not installed: {items}", "не установлены: {items}"),
    "install.env.fs_installed": ("installed", "установлены"),
    "install.env.fs_missing": ("missing: {items}", "не хватает: {items}"),
    "install.env.voices_count": ("{count} pcs, default: {default}", "{count} шт., по умолчанию: {default}"),
    "install.env.voices_empty": ("library is empty", "библиотека пуста"),
    "install.env.accounts_count": ("{count} account(s)", "{count} аккаунт(ов)"),
    "install.env.accounts_none": ("not added", "не добавлены"),
    "install.env.yes": ("present", "есть"),
    "install.env.ssh_auto": ("will be created automatically on first launch", "будет создан автоматически при первом запуске"),
    "install.env.bundled": ("bundled", "встроен"),
    "install.env.not_found": ("not found", "не найден"),
    "install.drv.installed": ("installed: {name}", "установлен: {name}"),
    "install.drv.not_installed": ("not installed", "не установлен"),
    "install.drv.yes": ("yes", "да"),
    "install.drv.btn_done": ("✓  Cable installed", "✓  Кабель установлен"),
    "install.drv.title_win": ("VB-Audio Virtual Cable (Windows)", "VB-Audio Virtual Cable (Windows)"),
    "install.drv.title_mac": ("BlackHole 2ch (macOS)", "BlackHole 2ch (macOS)"),
    "install.drv.title_linux": ("PipeWire/PulseAudio virtual cable (Linux)", "Виртуальный кабель PipeWire/PulseAudio (Linux)"),
    "install.drv.desc_win": (
        "VirtualLive sends the changed voice to the virtual cable and games / Discord take "
        "the sound from it. The VirtualLive installer does not bundle VB-Cable — the button "
        "downloads the official package from vb-audio.com (donationware) and runs the author's "
        "installer. Windows must be restarted after installing the driver.",
        "VirtualLive отправляет изменённый голос в виртуальный кабель, а игра/Discord "
        "берут звук из него. Установщик VirtualLive не включает VB-Cable в себя — "
        "кнопка скачивает официальный пакет с vb-audio.com (donationware) и запускает "
        "установщик автора. После установки драйвера нужна перезагрузка Windows.",
    ),
    "install.drv.desc_mac": (
        "VirtualLive sends the changed voice to BlackHole 2ch and games / Discord take the "
        "sound from it. The button downloads the official BlackHole 2ch from existential.audio "
        "and installs it (an administrator password is required).",
        "VirtualLive отправляет изменённый голос в BlackHole 2ch, а игра/Discord берут "
        "звук из него. Кнопка скачивает официальный BlackHole 2ch с existential.audio "
        "и устанавливает его (потребуется пароль администратора).",
    ),
    "install.drv.desc_linux": (
        "VirtualLive sends the changed voice to the virtual device “VirtualLive_Cable” and "
        "games / Discord take the sound from it (Monitor). It is created by a PipeWire/PulseAudio "
        "config in your profile — root rights are not needed.",
        "VirtualLive отправляет изменённый голос в виртуальное устройство "
        "«VirtualLive_Cable», а игра/Discord берут звук из него (Monitor). Создаётся "
        "конфигом PipeWire/PulseAudio в вашем профиле — root-права не нужны.",
    ),
    "install.drv.btn_win": ("⬇  Install VB-Cable", "⬇  Установить VB-Cable"),
    "install.drv.btn_mac": ("⬇  Install BlackHole 2ch", "⬇  Установить BlackHole 2ch"),
    "install.drv.btn_linux": ("⬇  Create virtual cable", "⬇  Создать виртуальный кабель"),
    "install.base_state_installed": ("✓ Installed to {dir}", "✓ Установлены в {dir}"),
    "install.base_state_missing": ("Not installed (needed: {items})", "Не установлены (нужны: {items})"),
    "install.fs_state_gfpgan_opt": ("GFPGAN (optional) ✗", "GFPGAN (опционально) ✗"),
    "install.voices_installed": ("Installed:\n{lines}", "Установлены:\n{lines}"),
    "install.voices_none": ("No voices installed yet.", "Голоса пока не установлены."),
    "install.voices_epochs": ("{n} ep.", "{n} эп."),
    "install.accounts_email_none": ("email not specified", "email не указан"),
    "install.accounts_connected": ("Connected: {count}\n{lines}", "Подключено: {count}\n{lines}"),
    "install.accounts_none": (
        "No accounts added. Click “Sign in with Google…” — a browser opens, sign in to your "
        "account and allow access.",
        "Аккаунты не добавлены. Нажмите «Войти через Google…» — "
        "откроется браузер, войдите в свой аккаунт и разрешите доступ.",
    ),
    "install.catalog_installed": ("✓ Installed", "✓ Установлен"),
    "install.catalog_download": ("⬇ Download", "⬇ Скачать"),
    "install.busy_wait": ("Wait for the current operation to finish.", "Дождитесь завершения текущей операции."),
    "install.task_done": ("{title} — done", "{title} — готово"),
    "install.task_error": ("{title} — error", "{title} — ошибка"),
    "install.log_error": ("ERROR: %s", "ОШИБКА: %s"),
    "install.log_hint": ("Hint: %s", "Подсказка: %s"),
    "install.log_ok": ("OK: %s", "OK: %s"),
    "install.reboot_question": (
        "The virtual cable driver is installed.\n\nWindows needs a restart to activate it.\n"
        "Restart the computer now?",
        "Драйвер виртуального кабеля установлен.\n\n"
        "Чтобы Windows его активировала, нужна перезагрузка.\n"
        "Перезагрузить компьютер сейчас?",
    ),
    "install.reboot_cmd": ("VirtualLive: restart to activate VB-Cable", "VirtualLive: перезагрузка для активации VB-Cable"),
    "install.reboot_scheduled": ("Restart scheduled in 8 seconds.", "Перезагрузка запланирована через 8 секунд."),
    "install.reboot_failed": ("Could not restart: %r", "Не удалось перезагрузить: %r"),
    "install.open_dir_failed": ("Could not open the folder: %s", "Не удалось открыть папку: %s"),
    "install.cable_already": ("The virtual cable is already installed.", "Виртуальный кабель уже установлен."),
    "install.task.driver": ("Installing the virtual cable", "Установка виртуального кабеля"),
    "install.task.base": ("Downloading base voice models", "Загрузка базовых моделей голоса"),
    "install.task.fs": ("Downloading face-swap models", "Загрузка моделей замены лиц"),
    "install.task.models": ("Downloading models", "Загрузка моделей"),
    "install.task.voice": ("Installing voice “{name}”", "Установка голоса «{name}»"),
    "install.task.voice_file": ("Importing a voice from a file", "Импорт голоса из файла"),
    "install.task.voice_url": ("Downloading a voice by link", "Загрузка голоса по ссылке"),
    "install.step.base": ("Base voice models", "Базовые модели голоса"),
    "install.step.fs": ("Face-swap models", "Модели замены лиц"),
    "install.models_already": ("Models are already installed.", "Модели уже установлены."),
    "install.models_installed": ("Models installed.", "Модели установлены."),
    "install.error_word": ("error", "ошибка"),
    "install.voice_installed_hint": (
        "The voice is installed. Open the Voice tab to select it.",
        "Голос установлен. Откройте вкладку «Голос», чтобы выбрать его.",
    ),
    "install.pick_voice_archive": ("Choose a voice archive (.zip / .mimivoice)", "Выберите архив голоса (.zip / .mimivoice)"),
    "install.filetype_voice_archive": ("Voice archive", "Архив голоса"),
    "install.filetype_all": ("All files", "Все файлы"),
    "install.voice_url_title": ("Voice by link", "Голос по ссылке"),
    "install.voice_url_prompt": (
        "Paste a direct link to a .zip with a voice (standard / RVC export):",
        "Вставьте прямую ссылку на .zip с голосом (стандарт / RVC export):",
    ),
    "install.url_invalid": ("The link must start with http:// or https://", "Ссылка должна начинаться с http:// или https://"),
    "install.login_start_failed": ("Could not start sign-in: %r", "Не удалось запустить вход: %r"),
    "install.login_on_voice_tab": (
        "Google sign-in is available in the Voice tab — click “Add Google account” there.",
        "Вход в Google доступен на вкладке «Голос» — нажмите «Добавить Google-аккаунт».",
    ),
    "install.accounts_read_failed": ("Could not read the account list: %r", "Не удалось прочитать список аккаунтов: %r"),
    "install.downloading": ("Downloading", "Загрузка"),
    "install.preparing": ("Preparing", "Подготовка"),
    "install.extracting": ("Extracting", "Распаковка"),
    "install.verifying": ("Verifying", "Проверка"),
    "install.cancelling": ("Cancelling…", "Отмена…"),
    "install.progress_unknown": ("Working…", "Выполняется…"),
    "install.task_running": ("{title}…", "{title}…"),
    "install.cancel": ("Cancel", "Отмена"),
    "install.eta_left": ("{eta} left", "осталось {eta}"),
    "install.progress_detail": ("{pct}% · {done} / {total} · {rate} · {eta}",
                                "{pct}% · {done} / {total} · {rate} · {eta}"),
    "install.progress_detail_unknown": ("{pct}% · {done} / {total} · {rate}",
                                        "{pct}% · {done} / {total} · {rate}"),
    "install.progress_detail_nototal": ("{done} downloaded · {rate} · {eta}",
                                        "скачано {done} · {rate} · {eta}"),
    "install.progress_detail_nototal_norate": ("{done} downloaded · {rate}",
                                               "скачано {done} · {rate}"),
    "install.working": ("Working…", "Выполняется…"),
    # --- driver/installer messages (English in EN mode) ---
    "drv.vbcable.too_small": ("The downloaded VB-Cable package is too small (%s bytes).", "Скачанный пакет VB-Cable слишком мал (%s байт)."),
    "drv.unpacker_missing": ("No unpacker available to extract the driver package.", "Нет распаковщика для архива драйвера."),
    "drv.download_failed": ("Could not download the driver package: %s", "Не удалось скачать пакет драйвера: %s"),
    "drv.checksum_failed": ("Checksum mismatch (file corrupted).", "Контрольная сумма не совпала (файл повреждён)."),
    "drv.unpack_failed": ("Could not extract the package: %s", "Не удалось распаковать пакет: %s"),
}

# English -> Russian reverse index for key-based texts (used by tests / toggles)
_EN_RU: dict[str, str] = {}


def t(key: str, *args, **fmt) -> str:
    """Translate a key from :data:`TEXTS` into the current language.

    ``t("install.task.voice", name="Demo")`` formats ``{name}`` placeholders;
    a single positional argument fills a ``%s`` / ``{0}`` placeholder too
    (``t("install.log_ok", msg)``), which older call sites rely on.  Missing
    keys fall back to the key itself (never raises).
    """
    lang = current_language()
    pair = TEXTS.get(key)
    if pair is None:
        text = key
    else:
        text = pair[1] if lang == "ru" else pair[0]
    if fmt or args:
        try:
            if fmt:
                return text.format(**fmt)
            if "{" in text:
                return text.format(*args)
            return text % (args[0] if len(args) == 1 else args)
        except Exception:  # noqa: BLE001
            try:
                if fmt:
                    return text % tuple(fmt.values())
                return text % (args[0] if len(args) == 1 else args)
            except Exception:  # noqa: BLE001
                return text
    return text


# --------------------------------------------------------------------------- #
# Russian-literal table (voice / face-swap tabs, dialogs, installer logs)
# --------------------------------------------------------------------------- #
# English is the default: every visible Russian literal used by the legacy
# tabs should have an entry here.  Only RU->EN is stored; the reverse index is
# derived (first entry wins).
RU_EN: dict[str, str] = {
    # ---- common ----
    "Готово": "Done",
    "Готово к работе": "Ready",
    "Готово к запуску": "Ready to start",
    "Отмена…": "Cancelling…",
    "Отменено": "Cancelled",
    "Отменить": "Cancel",
    "Закрыть": "Close",
    "Ошибка": "Error",
    "Ошибка: ": "Error: ",
    "Ошибка: %s": "Error: %s",
    "Неизвестная ошибка": "Unknown error",
    "неизвестная ошибка": "unknown error",
    "Да": "Yes",
    "Нет": "No",
    "да": "yes",
    "назад": "back",
    "Повторить": "Retry",
    "Продолжить": "Continue",
    "Вкл": "On",
    "Выкл": "Off",
    "вкл": "on",
    "выкл": "off",
    "выкл": "off",
    "ВКЛ": "ON",
    "ВЫКЛ": "OFF",
    "—": "—",
    "— ": "— ",

    # ---- voice/ui_modern.py ----
    "VirtualLive — голос": "VirtualLive — Voice",
    "Голос (RVC v2)": "Voice (RVC v2)",
    "Микрофон → RVC (Colab T4 или локальная GPU) → виртуальный кабель → игра":
        "Microphone → RVC (Colab T4 or local GPU) → virtual cable → game",
    "Где считать голос:": "Where to run the voice:",
    "Авто": "Auto",
    "Colab T4": "Colab T4",
    "Локально": "Local",
    "▶  Запустить голос": "▶  Start voice",
    "■  Остановить": "■  Stop",
    "ГОЛОС": "VOICE",
    "➕ Добавить голос": "➕ Add voice",
    "🎙 Создать голос (обучить)": "🎙 Create voice (train)",
    "ЗВУК": "SOUND",
    "Микрофон": "Microphone",
    "Выход в игру": "Output to game",
    "Чувствительность": "Sensitivity",
    "низкая": "low",
    "средняя": "medium",
    "высокая": "high",
    "Усиление микрофона": "Microphone gain",
    "Громкость голоса (в кабель)": "Voice volume (to cable)",
    "Слушать себя (наушники; может быть эхо!)": "Hear yourself (headphones; may echo!)",
    "Подавление фона (шум ПК / вентилятор)": "Background suppression (PC noise / fan)",
    "🎤 Проверить микрофон": "🎤 Test microphone",
    "уровень: —": "level: —",
    "уровень: %.3f": "level: %.3f",
    "уровень: %s": "level: %s",
    "КАЧЕСТВО ГОЛОСА (RVC v2)": "VOICE QUALITY (RVC v2)",
    "Пресет": "Preset",
    "Сбалансированный": "Balanced",
    "Мягче / естественнее": "Softer / more natural",
    "Ярче тембр": "Brighter timbre",
    "Свои настройки": "Custom",
    "Pitch (полутонов)": "Pitch (semitones)",
    "Index rate (сходство тембра)": "Index rate (timbre similarity)",
    "Protect (защита согласных)": "Protect (consonant protection)",
    "Буфер (задержка), с": "Buffer (latency), s",
    "0.80 с": "0.80 s",
    "%.2f с": "%.2f s",
    "Изменения сохраняются автоматически и применяются на лету":
        "Changes are saved automatically and applied live",
    "COLAB-АККАУНТЫ (мульти-аккаунт)": "COLAB ACCOUNTS (multi-account)",
    "проверяю…": "checking…",
    "➕ Добавить Google-аккаунт": "➕ Add Google account",
    "ПОДСКАЗКИ": "TIPS",
    "ЛОГ": "LOG",
    "ЛОГ ": "LOG ",
    "• В игре / Discord выбери микрофон виртуального кабеля: Windows — «CABLE Output (VB-Audio Virtual Cable)», "
    "macOS — «BlackHole 2ch», Linux — «VirtualLive_Cable».\n"
    "• Голос НЕ запускается сам: открой вкладку и нажми «▶ Запустить голос».\n"
    "• «Авто» = сначала Colab T4 (перебор аккаунтов), при 503 — локальная GPU.\n"
    "• Если Colab-сессия оборвалась (простой или сеть), голос сам поднимет новую T4 и перезапустит клиент.\n"
    "• Все настройки применяются на лету и сохраняются в voice/settings.json.\n"
    "• Полный лог — в окне ниже и в voice/logs/launcher.log.":
        "• In game / Discord pick the virtual cable microphone: Windows — “CABLE Output (VB-Audio Virtual Cable)”, "
        "macOS — “BlackHole 2ch”, Linux — “VirtualLive_Cable”.\n"
        "• The voice does NOT start by itself: open the tab and click “▶ Start voice”.\n"
        "• “Auto” = Colab T4 first (tries accounts), local GPU on 503.\n"
        "• If the Colab session drops (idle or network), the voice brings up a new T4 and restarts the client.\n"
        "• All settings are applied live and saved to voice/settings.json.\n"
        "• The full log is in the box below and in voice/logs/launcher.log.",
    "Голос выбран: %s": "Voice selected: %s",
    "Голос: %s": "Voice: %s",
    "Переключаю голос…": "Switching voice…",
    "Не удалось переключить голос": "Could not switch the voice",
    "Голосов пока нет — установите голос во вкладке «Установка» "
    "или нажмите «Добавить голос» / «Создать голос».":
        "No voices yet — install a voice in the “Install” tab "
        "or click “Add voice” / “Create voice”.",
    "Активный голос: %s  |  база: %s  |  эпох: %s  |  %s  |  источник: %s":
        "Active voice: %s  |  base: %s  |  epochs: %s  |  %s  |  source: %s",
    "обучен RVC v2": "trained with RVC v2",
    "обучен здесь (Colab)": "trained here (Colab)",
    "импортирован": "imported",
    "Active voice: %s  |  база: %s  |  эпох: %s  |  %s  |  источник: %s":
        "Active voice: %s  |  base: %s  |  epochs: %s  |  %s  |  source: %s",
    "Активный голос: %s  |  base: %s  |  эпох: %s  |  %s  |  источник: %s":
        "Active voice: %s  |  base: %s  |  epochs: %s  |  %s  |  source: %s",
    "источник: импортирован": "source: imported",
    "источник: обучен RVC v2": "source: trained with RVC v2",
    "источник: обучен здесь (Colab)": "source: trained here (Colab)",
    "%s эп.": "%s ep.",
    "%.0f Гц": "%.0f Hz",
    "Переключаю режим…": "Switching mode…",
    "Авто: Colab T4 → локальная GPU при 503": "Auto: Colab T4 → local GPU on 503",
    "Только Colab T4 (без локального fallback)": "Colab T4 only (no local fallback)",
    "Только локальная GPU (без Colab)": "Local GPU only (no Colab)",
    "Микрофон молчит — проверь гарнитуру": "Microphone is silent — check your headset",
    "Запускаю…": "Starting…",
    "Останавливаю…": "Stopping…",
    "Остановлено": "Stopped",
    "Остановлено: ": "Stopped: ",
    "Поднимаю локальный сервер на GPU…": "Starting the local GPU server…",
    "Голос работает (локальная GPU)": "Voice is running (local GPU)",
    "Голос работает (Colab, аккаунт %s)": "Voice is running (Colab, account %s)",
    "Голос работает (Colab, аккаунт ?)": "Voice is running (Colab, account ?)",
    "Клиент перезапускается…": "Restarting the client…",
    "Colab T4 получена, поднимаю сервер (повтор)…": "Colab T4 acquired, starting the server (retry)…",
    "Сервер не запустился": "The server did not start",
    "Клиент остановился": "The client stopped",
    "Вход в Google недоступен": "Google sign-in is unavailable",
    "colab-cli не установлен": "colab-cli is not installed",
    "Аккаунт добавлен": "Account added",
    "Вход не завершён": "Sign-in not completed",
    "Добавляю Google-аккаунт…": "Adding a Google account…",
    "не найдены (нажми «Добавить Google-аккаунт»)": "none found (click “Add Google account”)",
    "нет авторизованных аккаунтов": "no authorised accounts",
    "Подключено %d из %d:": "Connected %d of %d:",
    "Подключено %d из %d:\n%s": "Connected %d of %d:\n%s",
    "аккаунт %s": "account %s",
    " — не авторизован": " — not authorised",
    "не найдено": "not found",
    "ошибка": "error",

    # ---- voice/voice_tab.py (logs + statuses, user-visible) ----
    "[settings] не удалось сохранить: %r": "[settings] could not save: %r",
    "[settings] не удалось записать control: %r": "[settings] could not write control: %r",
    "[settings] применено на сервере %s: pitch=%+.0f index=%.2f protect=%.2f":
        "[settings] applied on the server %s: pitch=%+.0f index=%.2f protect=%.2f",
    "[settings] сервер не принял настройки: %r": "[settings] the server rejected the settings: %r",
    "[settings] перезапускаю клиент (устройства / монитор / чувствительность)…":
        "[settings] restarting the client (devices / monitor / sensitivity)…",
    "[settings] клиент перезапущен с новыми настройками (сервер жив)":
        "[settings] client restarted with new settings (server is alive)",
    "[mode] переключаю режим — перезапускаю клиент…": "[mode] switching mode — restarting the client…",
    "[mode] переключаю режим…": "[mode] switching mode…",
    "[watch] перезапускаю клиент на другом сервере…": "[watch] restarting the client on another server…",
    "[watch] сервер Colab не ответил (%d/%d)…": "[watch] Colab server did not respond (%d/%d)…",
    "[watch] сервер Colab потерян (health/tunnel, %d/%d) — ищу новый T4…":
        "[watch] Colab server lost (health/tunnel, %d/%d) — looking for a new T4…",
    "[watch] не удалось закрыть старый туннель: %r": "[watch] could not close the old tunnel: %r",
    "[watch] слишком много переключений — перехожу на локальную GPU":
        "[watch] too many switches — falling back to the local GPU",
    "[watch] пауза %.0f с перед новым подъёмом T4…": "[watch] waiting %.0f s before bringing up a new T4…",
    "[cloud] готово: аккаунт %s, голос %s": "[cloud] ready: account %s, voice %s",
    "[cloud] этап: %s (T4 жива; проблема не в доступности GPU)":
        "[cloud] stage: %s (T4 is alive; this is not a GPU availability problem)",
    "[cloud] Colab не поднялась: ": "[cloud] Colab did not come up: ",
    "[voices] выбран голос: %s": "[voices] selected voice: %s",
    "[voices] сервер не запущен — голос «%s» станет активным при следующем запуске.":
        "[voices] the server is not running — voice “%s” will become active on the next start.",
    "[voices] сервер переключён на «%s»": "[voices] server switched to “%s”",
    "[voices] не удалось переключить голос на сервере": "[voices] could not switch the voice on the server",
    "[voices] ошибка переключения: %r": "[voices] switch error: %r",
    "[voices] сервер уже на голосе: %s": "[voices] the server already runs voice: %s",
    "[voices] переключаю сервер с «%s» на «%s»…": "[voices] switching the server from “%s” to “%s”…",
    "[voices] не удалось переключить на «%s» — сервер остаётся на «%s»":
        "[voices] could not switch to “%s” — the server stays on “%s”",
    "[voices] ошибка проверки голоса: %r": "[voices] voice check error: %r",
    "[voices] ошибка чтения библиотеки: %r": "[voices] could not read the library: %r",
    "[voices] не удалось открыть окно добавления: %r": "[voices] could not open the add-voice dialog: %r",
    "[voices] не удалось открыть студию обучения: %r": "[voices] could not open the training studio: %r",
    "[devices] не удалось получить список: %r": "[devices] could not list devices: %r",
    "[accounts] не удалось получить список: ": "[accounts] could not list accounts: ",
    "[accounts] подключено %d: %s": "[accounts] connected %d: %s",
    "[mic] устройство не найдено: %r (нажми «Проверить микрофон» после выбора)":
        "[mic] device not found: %r (click “Test microphone” after selecting it)",
    "[mic] слушаю 5 с: %s — скажи что-нибудь…": "[mic] listening for 5 s: %s — say something…",
    "[mic] ошибка: %r": "[mic] error: %r",
    "[mic] ": "[mic] ",
    "OK: микрофон слышит (пик %.2f)": "OK: the microphone hears you (peak %.2f)",
    "ТИХО: пик %.3f — проверь громкость/усиление микрофона":
        "QUIET: peak %.3f — check the microphone volume/gain",
    "ТИШИНА: микрофон не даёт звука (пик %.3f). Проверь кнопку mute на гарнитуре, "
    "разрешение на микрофон в системе и переподключи USB.":
        "SILENCE: the microphone gives no signal (peak %.3f). Check the headset mute button, "
        "the system microphone permission and reconnect USB.",
    "=== 1/3  Поднимаю Colab T4 (перебор аккаунтов) и туннель (1–3 мин) ===":
        "=== 1/3  Bringing up Colab T4 (trying accounts) and the tunnel (1–3 min) ===",
    "не удалось поднять Colab T4": "could not bring up Colab T4",
    "=== Локальный сервер на GPU этого ПК ===": "=== Local server on this PC's GPU ===",
    "[local] голос: %s": "[local] voice: %s",
    "=== Запускаю потоковый клиент (микрофон → сервер → кабель) ===":
        "=== Starting the streaming client (microphone → server → cable) ===",
    "Чувствительность микрофона: %s (%s)": "Microphone sensitivity: %s (%s)",
    "Громкость голоса (в кабель): %d%%": "Voice volume (to cable): %d%%",
    "Клиент: %s (Rust, ~10 МБ ОЗУ)": "Client: %s (Rust, ~10 MB RAM)",
    "Клиент: client_rvc.py (Python fallback)": "Client: client_rvc.py (Python fallback)",
    "=== Colab: T4 есть, но сервер не поднялся (%s) — повтор %d/2 ===":
        "=== Colab: T4 acquired, but the server did not start (%s) — retry %d/2 ===",
    "=== Переключаюсь на локальную GPU ===": "=== Falling back to the local GPU ===",
    "[!] Не удалось поднять ни Colab, ни локальный сервер.": "[!] Could not start either Colab or the local server.",
    "=== Сервер Colab потерян — ищу новый T4 (попытка %d/%d) ===":
        "=== Colab server lost — looking for a new T4 (attempt %d/%d) ===",
    "=== Клиент завершился (работал %.0f с) — перезапускаю (%d/%d) ===":
        "=== Client exited (ran for %.0f s) — restarting (%d/%d) ===",
    "[!] Клиент завершился.": "[!] The client has exited.",
    "[!] Ошибка: ": "[!] Error: ",
    "Сервер: %s": "Server: %s",
    "=== Добавляю Colab-аккаунт №%d: открою браузер с входом Google ===":
        "=== Adding Colab account #%d: opening a browser for Google sign-in ===",
    "[login] ссылка для входа: ": "[login] sign-in link: ",
    "[login] открыл браузер. Выбери Google-аккаунт, разреши доступ — вкладка сама закроется.":
        "[login] browser opened. Choose a Google account, allow access — the tab will close by itself.",
    "[login] не смог открыть браузер: ": "[login] could not open the browser: ",
    "[login] аккаунт добавлен: ": "[login] account added: ",
    "[login] готово — теперь при запуске аккаунты будут перебираться автоматически":
        "[login] done — accounts will now be tried automatically on start",
    "[login] вход не завершён (код ": "[login] sign-in not completed (code ",
    "). Можно повторить.": "). You can try again.",
    "[login] ошибка: ": "[login] error: ",
    "[login] не найден login_helper: %s": "[login] login_helper not found: %s",
    "[login] не найден python для входа (colab-cli / google-auth): %s":
        "[login] no python found for sign-in (colab-cli / google-auth): %s",
    "[login] python: ": "[login] python: ",

    # ---- voice/voice_ui.py ----
    "Добавить голос": "Add voice",
    "Добавить готовый голос": "Add an existing voice",
    "RVC-голос = папка/архив с voice.onnx, index.npy, rvc.json "
    "(голоса из стандартного приложения или любого RVC v2 48k).":
        "An RVC voice = a folder/archive with voice.onnx, index.npy, rvc.json "
        "(voices from the standard app or any RVC v2 48 kHz export).",
    "Найдены в стандартном приложении на этом ПК:": "Found in the standard app on this PC:",
    "Голоса из стандартного приложения (если установлено на этом ПК):":
        "Voices from the standard app (if installed on this PC):",
    "сканирую…": "scanning…",
    "Импортировать выбранный из стандартного приложения": "Import selected standard voice",
    "Импортировать выбранный": "Import selected",
    "Файл .mimivoice / .zip…": ".mimivoice / .zip file…",
    "Папка с голосом…": "Voice folder…",
    "Название (необязательно):": "Name (optional):",
    " эп.": " ep.",
    " Гц": " Hz",
    "  [уже добавлен]": "  [already added]",
    "Голоса стандартного приложения не найдены (или приложение не установлено). "
    "Импортируй файл .mimivoice/.zip или папку.":
        "No standard-app voices found (or the app is not installed). "
        "Import a .mimivoice/.zip file or a folder.",
    "[voices] скан стандартного приложения: %r": "[voices] standard app scan: %r",
    "Найдено: %d, новых: %d. Выбери и нажми «Импортировать».":
        "Found: %d, new: %d. Select one and click “Import”.",
    "Не удалось импортировать:\n%s": "Could not import:\n%s",
    "Выбери голос в списке.": "Select a voice in the list.",
    "Выбери файл голоса": "Choose a voice file",
    "Голос RVC / архив": "RVC voice / archive",
    "Все файлы": "All files",
    "Выбери папку с голосом (где лежит voice.onnx)": "Choose a voice folder (where voice.onnx lives)",
    "Создать голос — обучение": "Create voice — training",
    "Создать новый голос (RVC v2, 48 кГц, база TITAN Medium)":
        "Create a new voice (RVC v2, 48 kHz, TITAN Medium base)",
    "Нужно 3–15 минут чистой речи одного человека: читай текст или говори свободно, "
    "без музыки, эха и других голосов. Записи с микрофона или файлы (.wav/.mp3/.flac/.ogg/.m4a).":
        "You need 3–15 minutes of clean speech from one person: read a text or speak freely, "
        "without music, echo or other voices. Microphone recordings or files (.wav/.mp3/.flac/.ogg/.m4a).",
    "Название голоса:": "Voice name:",
    "(например: «Мой голос»)": "(e.g. “My voice”)",
    "  Записи  ": "  Recordings  ",
    "🎤 Записать с микрофона": "🎤 Record from microphone",
    "📁 Добавить файлы…": "📁 Add files…",
    "📂 Добавить папку…": "📂 Add folder…",
    "🗑 Убрать выбранное": "🗑 Remove selected",
    "Пока нет записей.": "No recordings yet.",
    "  Качество обучения  ": "  Training quality  ",
    "Уровень:": "Level:",
    "Эпох:": "Epochs:",
    "База: TITAN Medium, обучение на Colab T4. "
    "Время: 60 эпох ≈ 10–25 мин, 150 ≈ 30–60 мин, 250 ≈ 1–2 ч (зависит от длины записей).":
        "Base: TITAN Medium, training on Colab T4. "
        "Time: 60 epochs ≈ 10–25 min, 150 ≈ 30–60 min, 250 ≈ 1–2 h (depends on recording length).",
    "▶  Начать обучение": "▶  Start training",
    "■  Отменить обучение": "■  Cancel training",
    "Записей: %d, всего %.0f с, речи ≈ %.0f с.": "Recordings: %d, total %.0f s, speech ≈ %.0f s.",
    "Выбери записи голоса": "Choose voice recordings",
    "Аудио": "Audio",
    "Папка с записями": "Folder with recordings",
    "Записи": "Recordings",
    "В папке нет аудиофайлов.": "No audio files in the folder.",
    "не удалось добавить %s: %r": "could not add %s: %r",
    "Запись": "Recording",
    "с": "s",
    "setup": "setup",
    "starting": "starting",
    "running": "running",
    "importing": "importing",
    "switching": "switching",
    "Микрофон не найден: %s\nПроверь выбор микрофона в главном окне.":
        "Microphone not found: %s\nCheck the microphone selection in the main window.",
    "■ Стоп записи": "■ Stop recording",
    "Запись с микрофона: %s — говори текст (нажми «Стоп записи», когда закончишь)…":
        "Recording from the microphone: %s — speak the text (click “Stop recording” when done)…",
    "Запись пустая (микрофон молчит).": "The recording is empty (the microphone is silent).",
    "Запись получилась тихой (пик %.4f) — проверь микрофон.":
        "The recording is too quiet (peak %.4f) — check the microphone.",
    "запись с микрофона (%.0f с)": "microphone recording (%.0f s)",
    "Записано %.0f с (пик %.2f).": "Recorded %.0f s (peak %.2f).",
    "Ошибка записи: %r": "Recording error: %r",
    "Сначала добавь записи (микрофон или файлы).": "Add recordings first (microphone or files).",
    "Мой голос": "My voice",
    "Минимум 10 эпох.": "Minimum 10 epochs.",
    "Записей всего %.0f с — голос может получиться плохим.\nВсё равно начать?":
        "Recordings total only %.0f s — the voice may turn out poor.\nStart anyway?",
    "=== Старт: %s | %d записей, %.0f с | %d эпох ===":
        "=== Start: %s | %d recordings, %.0f s | %d epochs ===",
    "Colab T4 ещё не поднят — поднимаю (1–3 мин)…": "Colab T4 is not up yet — bringing it up (1–3 min)…",
    "Не удалось поднять Colab T4: %s. Попробуй «▶ Запустить голос» в главном окне.":
        "Could not bring up Colab T4: %s. Try “▶ Start voice” in the main window.",
    "Сервер: %s (аккаунт %s).": "Server: %s (account %s).",
    "ОШИБКА: ": "ERROR: ",
    "Подготовка движка на T4…": "Preparing the engine on T4…",
    "шаг %d/%d": "step %d/%d",
    " | эпоха %d/%d": " | epoch %d/%d",
    " | осталось ~%d мин": " | ~%d min left",
    "Готово: %s": "Done: %s",
    "=== ГОТОВО: голос «%s» добавлен и выбран ===": "=== DONE: voice “%s” added and selected ===",
    "Обучение": "Training",
    "Голос установлен. Закрыть окно обучения?": "The voice is installed. Close the training window?",
    "Отменяю обучение…": "Cancelling training…",
    "■ Стоп записи   %.2f": "■ Stop recording   %.2f",
    "Обучение ещё идёт. Отменить его и закрыть окно?":
        "Training is still running. Cancel it and close the window?",
    "ошибка окна обучения: %r": "training window error: %r",
    "ошибка окна: %r": "window error: %r",
    "не удалось добавить %s: %r": "could not add %s: %r",

    # ---- faceswap/fs_tab.py (main labels / buttons / statuses) ----
    "VirtualLive · Замена лиц": "VirtualLive · Face Swap",
    "Замена лиц на фото и видео — локально или на общем Colab T4":
        "Face swap for photos and video — locally or on the shared Colab T4",
    "Фото": "Photo",
    "Видео": "Video",
    "Веб-камера": "Webcam",
    "Лицо-источник": "Source face",
    "Чьё лицо будем подставлять": "Whose face to use",
    "Фото не выбрано\n\nНажмите «Загрузить фото лица…»": "No photo selected\n\nClick “Load face photo…”",
    "Загрузить фото лица…": "Load face photo…",
    "Заменить фото лица…": "Replace face photo…",
    "Лицо не выбрано": "No face selected",
    "Какое лицо взять:": "Which face to use:",
    "Лицо 1": "Face 1",
    "Лицо %d (%s px², %.2f)": "Face %d (%s px², %.2f)",
    "Лицо %d": "Face %d",
    "Настройки": "Settings",
    "Точность детекции": "Detection accuracy",
    "Быстрее (320)": "Faster (320)",
    "Качественнее (640)": "Better (640)",
    "Какие лица менять": "Which faces to swap",
    "Самое крупное": "Largest",
    "Все лица": "All faces",
    "Где считать": "Where to run",
    "Улучшение лица": "Face enhancement",
    "GFPGAN-1024 (на Colab — быстро)": "GFPGAN-1024 (fast on Colab)",
    "Внешний вид (Deep-Live-Cam)": "Look (Deep-Live-Cam)",
    "Настоящий пайплайн Deep-Live-Cam: маска, лоб, рот, Poisson, прозрачность и резкость.":
        "The real Deep-Live-Cam pipeline: mask, forehead, mouth, Poisson, opacity and sharpness.",
    "Маска вклейки": "Paste mask",
    "DLC (мягкий овал)": "DLC (soft oval)",
    "Мягкая (наша)": "Soft (ours)",
    "Мультибэнд (наша)": "Multiband (ours)",
    "Маска вклейки: %s": "Paste mask: %s",
    "Свой лоб (0 — выкл)": "Own forehead (0 = off)",
    "Сохранять свой рот": "Keep own mouth",
    "Poisson-вклейка (бесшовные края)": "Poisson paste (seamless edges)",
    "Прозрачность": "Opacity",
    "Резкость": "Sharpness",
    "Подгонять цвет под цель (LAB)": "Match colour to target (LAB)",
    "Плавность кадров (интерполяция, видео/камера)": "Frame smoothing (interpolation, video/webcam)",
    "Сила плавности": "Smoothing strength",
    "Модели: InsightFace buffalo_l + inswapper_128 (non-commercial research).\n"
    "Colab T4 — ОБЩИЙ с голосовым ченджером: одна T4 и один туннель на оба приложения.\n"
    "Локально данные никуда не уходят.":
        "Models: InsightFace buffalo_l + inswapper_128 (non-commercial research).\n"
        "Colab T4 is SHARED with the voice changer: one T4 and one tunnel for both apps.\n"
        "Local mode never sends your data anywhere.",
    "Открыть папку с результатом": "Open the results folder",
    "Целевое фото не выбрано\n\nНажмите «Выбрать фото…»": "No target photo selected\n\nClick “Choose photo…”",
    "Выбрать фото…": "Choose photo…",
    "Поменять лица": "Swap faces",
    "Результат сохранится в папку outputs с датой и временем.":
        "The result is saved to the outputs folder with date and time.",
    "Целевое видео не выбрано\n\nНажмите «Выбрать видео…»": "No target video selected\n\nClick “Choose video…”",
    "Выбрать видео…": "Choose video…",
    "Обработать видео": "Process video",
    "Звук сохраняется (ffmpeg). Colab T4: ~10 fps на видео; локально ~0.7–1 fps на 4 ГБ GPU. "
    "Кнопка «Отменить» останавливает обработку.":
        "Audio is kept (ffmpeg). Colab T4: ~10 fps on video; local: ~0.7–1 fps on a 4 GB GPU. "
        "The “Cancel” button stops processing.",
    "Экспериментально: замена лица в реальном времени. "
    "На 4 ГБ GPU лицо обновляется примерно 2–4 раза в секунду "
    "(асинхронный свап), превью идёт быстрее. Камера может отсутствовать — "
    "тогда появится сообщение.":
        "Experimental: real-time face swap. "
        "On a 4 GB GPU the face updates about 2–4 times per second "
        "(async swap); the preview is faster. A camera may be absent — "
        "then a message appears.",
    "Камера не запущена\n\nВыберите камеру, способ вывода и нажмите «Запустить камеру»":
        "Camera is not running\n\nChoose a camera, an output mode and click “Start camera”",
    "Вывод:": "Output:",
    "Превью в окне": "Preview in window",
    "Виртуальная камера": "Virtual camera",
    "Камера:": "Camera:",
    "Камера 0": "Camera 0",
    "Камера %d (%s)": "Camera %d (%s)",
    "Камера %d (%s) — источник-заглушка": "Camera %d (%s) — dummy source",
    "Найти камеры": "Find cameras",
    "Запустить камеру": "Start camera",
    "Остановить камеру": "Stop camera",
    "InsightFace 2.2 · inswapper_128 · ONNX Runtime ": "InsightFace 2.2 · inswapper_128 · ONNX Runtime ",
    " · модели: non-commercial research use only": " · models: non-commercial research use only",
    "Вкладка «Замена лиц» остановлена.": "The Face Swap tab has stopped.",
    "Запуск обработки фото на Colab T4…": "Starting photo processing on Colab T4…",
    "Запуск обработки фото локально…": "Starting photo processing locally…",
    "Запуск обработки видео на Colab T4…": "Starting video processing on Colab T4…",
    "Запуск обработки видео локально…": "Starting video processing locally…",
    "Выберите целевое фото.": "Choose a target photo.",
    "Выберите видео.": "Choose a video.",
    "Выберите фото с лицом": "Choose a photo with a face",
    "Изображения": "Images",
    "Выберите целевое фото": "Choose the target photo",
    "Выберите видео": "Choose a video",
    "Видео": "Video",
    "Видео не найдено": "Video not found",
    "Поиск лиц…": "Looking for faces…",
    "Поиск лиц… (новое фото принято, обработаю следом)": "Looking for faces… (new photo received, processing it next)",
    "Загружаю фото: %s…": "Loading photo: %s…",
    "Не удалось прочитать: %s": "Could not read: %s",
    "Лицо не найдено. Попробуйте другое фото (анфас, крупнее).":
        "No face found. Try another photo (front-facing, larger).",
    "Найдено лиц: %d": "Faces found: %d",
    "Ошибка камеры: %s": "Camera error: %s",
    "Камера: %.1f fps · вывод: %s · лицо обновляется ~2–4 раза/с":
        "Camera: %.1f fps · output: %s · face updates ~2–4 times/s",
    "виртуальная камера": "virtual camera",
    "превью": "preview",
    "Остановка камеры…": "Stopping the camera…",
    "Поиск камер…": "Looking for cameras…",
    "Поиск доступных камер (может занять несколько секунд)…":
        "Looking for available cameras (may take a few seconds)…",
    "Дождитесь завершения обработки фото/видео.": "Wait for the photo/video processing to finish.",
    "Веб-камера работает только локально — Colab для камеры не используется.":
        "The webcam runs locally only — Colab is not used for the camera.",
    "Для веб-камеры используется локальный GPU (Colab — только для фото/видео).":
        "The webcam uses the local GPU (Colab is only for photos/video).",
    "Дождитесь завершения текущей операции или нажмите «Отменить».":
        "Wait for the current operation to finish or click “Cancel”.",
    "Сначала загрузите фото лица-источника.": "Load a source face photo first.",
    "На фото-источнике не найдено лицо — выберите другое фото.":
        "No face found in the source photo — choose another photo.",
    "Открыть папку с результатом": "Open the results folder",
    "Не удалось открыть папку: %s": "Could not open the folder: %s",
    "Папка результатов: %s": "Results folder: %s",
    "Выберите фото лица-источника": "Choose a source face photo",
    "Ошибка: %s": "Error: %s",
    "Ошибка загрузки фото-источника: %s": "Could not load the source photo: %s",
    "Целевое фото: %s — нажмите «Поменять лица»": "Target photo: %s — click “Swap faces”",
    "Целевое видео: %s": "Target video: %s",
    "Лицо-источник загружено: %s (лиц: %d)": "Source face loaded: %s (faces: %d)",
    "Выбрано лицо-источник: %s": "Source face selected: %s",
    "Не удалось прочитать изображение: %s (поддерживаются JPG, PNG, WEBP, BMP; HEIC/AVIF пересохраните в JPG)":
        "Could not read the image: %s (JPG, PNG, WEBP, BMP are supported; re-save HEIC/AVIF as JPG)",
    "Видео: %s\n%s×%s · %.1f fps · кадров: %d · длительность: %s":
        "Video: %s\n%s×%s · %.1f fps · frames: %d · duration: %s",
    "кадров: %d": "frames: %d",
    "длительность: %s": "duration: %s",
    "Не удалось открыть папку: %s": "Could not open the folder: %s",
    "Готово (Colab T4): заменено лиц — %d, %.1f с": "Done (Colab T4): faces swapped — %d, %.1f s",
    "Готово (Colab T4): %d кадров, %.1f с": "Done (Colab T4): %d frames, %.1f s",
    "Готово: заменено лиц — %d, %.1f с": "Done: faces swapped — %d, %.1f s",
    "Готово за %.1f с": "Done in %.1f s",
    "Готово (общий T4)": "Done (shared T4)",
    "Общий T4 недоступен (%s) — отдельная сессия faceswap":
        "Shared T4 unavailable (%s) — using a separate faceswap session",
    "Colab не смог обработать %s: %s": "Colab could not process %s: %s",
    "Colab T4 недоступна: %s — переключите «Где считать» на «Локально» и повторите.":
        "Colab T4 unavailable: %s — switch “Where to run” to “Local” and try again.",
    "Colab T4 недоступна или вернула ошибку. Переключите «Где считать» на "
    "«Локально» и повторите — локально работает без интернета и T4.":
        "Colab T4 is unavailable or returned an error. Switch “Where to run” to "
        "“Local” and try again — local mode works without internet and T4.",
    "Colab T4 · аккаунт %s": "Colab T4 · account %s",
    "Colab T4 общий · аккаунт %s": "Shared Colab T4 · account %s",
    "Colab T4 общий · подключение": "Shared Colab T4 · connecting",
    "Colab T4 · локально": "Colab T4 · local",
    "Colab T4": "Colab T4",
    "T4 уже поднята (голос RVC работает). Сервис замены лиц подключится "
    "к ней при первом запуске — вторая T4 не создаётся.":
        "T4 is already up (the RVC voice is running). The face-swap service will connect "
        "to it on first launch — no second T4 is created.",
    "Общий T4 сейчас не запущен — при первом запуске он будет поднят "
    "автоматически (1–3 мин), и голос RVC сможет работать на нём же. "
    "Если T4 недоступна, переключите на «Локально».":
        "The shared T4 is not running now — it will be brought up automatically on first "
        "launch (1–3 min), and the RVC voice can run on it too. "
        "If T4 is unavailable, switch to “Local”.",
    "T4 сейчас не запущена — при первом запуске сессия «faceswap» будет создана "
    "автоматически (1–3 мин). Если T4 недоступна, можно переключить на «Локально».":
        "T4 is not running now — on first launch the “faceswap” session will be created "
        "automatically (1–3 min). If T4 is unavailable, switch to “Local”.",
    "Colab T4 — ОБЩИЙ с голосовым ченджером: одна T4 и один туннель. "
    "Фото/видео уходят на неё и возвращаются готовыми; если голос RVC уже "
    "работает, вторая T4 не создаётся. Веб-камера всегда работает локально.":
        "Colab T4 is SHARED with the voice changer: one T4 and one tunnel. "
        "Photos/videos go there and come back ready; if the RVC voice is already "
        "running, no second T4 is created. The webcam always runs locally.",
    "Локально: %s на этом ПК. На небольшом GPU — медленнее; "
    "GFPGAN локально включайте только для фото.":
        "Local: %s on this PC. Slower on a small GPU; "
        "enable GFPGAN locally for photos only.",
    "Точность детекции: %s": "Detection accuracy: %s",
    "Где считать: %s": "Where to run: %s",
    "Улучшение лица (GFPGAN): %s": "Face enhancement (GFPGAN): %s",
    "Вывод камеры: %s": "Camera output: %s",
    "Найдено камер: %d (%s)": "Cameras found: %d (%s)",
    "Физическая камера не найдена. В списке — виртуальная камера: "
    "она используется как источник-заглушка (в неё можно транслировать кадры "
    "из OBS или тестового скрипта). Для реальной камеры подключите её и нажмите "
    "«Найти камеры».":
        "No physical camera found. The list shows a virtual camera: it is used as a "
        "dummy source (you can stream frames into it from OBS or a test script). "
        "For a real camera, connect it and click “Find cameras”.",
    "Камеры не найдены. Подключите камеру и нажмите «Найти камеры» ещё раз. "
    "Можно продолжить работу с фото и видео.":
        "No cameras found. Connect a camera and click “Find cameras” again. "
        "You can keep working with photos and video.",
    "Виртуальная камера готова (%s). В OBS / Discord / игре выберите "
    "камеру «%s». Превью в этом окне тоже показывается.":
        "The virtual camera is ready (%s). In OBS / Discord / game pick "
        "the “%s” camera. The preview is also shown in this window.",
    "Виртуальная камера пока недоступна: %s Пока можно использовать «Превью в окне».":
        "The virtual camera is not available yet: %s You can use “Preview in window” meanwhile.",
    "Запуск камеры %d (%s)…": "Starting camera %d (%s)…",
    "Запуск камеры %d (%s)": "Starting camera %d (%s)",
    "Вкладка «Замена лиц» остановлена.": "The Face Swap tab has stopped.",
    "Выберите фото лица-источника": "Choose a source face photo",
    "Результат: %s": "Result: %s",

    # ---- faceswap/faceswap_main.py ----
    "VirtualLive — ошибка": "VirtualLive — error",
    "VirtualLive — ошибка запуска": "VirtualLive — startup error",
    "Произошла непредвиденная ошибка:\n\n%s\n\nПодробности: %s":
        "An unexpected error occurred:\n\n%s\n\nDetails: %s",
    "Не удалось загрузить приложение:\n\n%s": "Could not load the application:\n\n%s",

    # ---- install tab / installer / drivers log lines ----
    "Базовые модели голоса уже установлены.": "Base voice models are already installed.",
    "Скачиваю базовые модели RVC (%s)…": "Downloading base RVC models (%s)…",
    "Распаковываю базовые модели…": "Extracting base models…",
    "Базовые модели голоса установлены.": "Base voice models installed.",
    "Базовые модели неполные.": "Base models are incomplete.",
    "Не удалось скачать базовые модели: %s": "Could not download base models: %s",
    "Проверьте интернет и повторите, либо скачайте вручную: %s":
        "Check your internet connection and retry, or download manually: %s",
    "Не удалось распаковать архив базовых моделей: %s": "Could not extract the base models archive: %s",
    "В архиве нет файлов: %s": "The archive is missing files: %s",
    "%s уже на месте.": "%s is already present.",
    "Скачиваю %s (%s)…": "Downloading %s (%s)…",
    "Распаковываю buffalo_l…": "Extracting buffalo_l…",
    "buffalo_l: не удалось распаковать": "buffalo_l: could not extract",
    "Скачиваю голос «%s» (%s)…": "Downloading voice “%s” (%s)…",
    "Устанавливаю голос в библиотеку…": "Installing the voice into the library…",
    "Голос установлен: %s (%s)": "Voice installed: %s (%s)",
    "Не удалось скачать голос: %s": "Could not download the voice: %s",
    "Не удалось импортировать голос: %s": "Could not import the voice: %s",
    "Голос добавлен: %s (%s)": "Voice added: %s (%s)",
    "Скачиваю голос по ссылке…": "Downloading the voice by link…",
    "Не удалось скачать: %s": "Could not download: %s",
    "Голос удалён: %s": "Voice removed: %s",
    "Не удалось удалить голос: %s": "Could not remove the voice: %s",
    "VB-Cable уже установлен — установка не требуется.": "VB-Cable is already installed — nothing to do.",
    "VB-Cable уже установлен.": "VB-Cable is already installed.",
    "Скачиваю официальный пакет VB-Cable с vb-audio.com…": "Downloading the official VB-Cable package from vb-audio.com…",
    "Не удалось скачать VB-Cable: %s": "Could not download VB-Cable: %s",
    "Скачайте вручную: %s": "Download manually: %s",
    "Распаковываю пакет…": "Extracting the package…",
    "Не удалось распаковать VB-Cable: %s": "Could not extract VB-Cable: %s",
    "В пакете VB-Cable не найден установщик.": "The VB-Cable installer was not found in the package.",
    "Запускаю официальный установщик VB-Cable (нужно подтвердить UAC)…":
        "Running the official VB-Cable installer (confirm the UAC prompt)…",
    "Установщик VB-Cable не был запущен (код %s).": "The VB-Cable installer was not started (code %s).",
    "Можно установить позже из вкладки «Установка».": "You can install it later from the “Install” tab.",
    "VB-Cable установлен.": "VB-Cable installed.",
    "Установщик завершился; проверьте звуковые устройства после перезагрузки.":
        "The installer finished; check the audio devices after a restart.",
    "VB-Cable установлен. Для активации драйвера нужна перезагрузка компьютера.":
        "VB-Cable installed. A computer restart is required to activate the driver.",
    "BlackHole уже установлен — установка не требуется.": "BlackHole is already installed — nothing to do.",
    "BlackHole уже установлен.": "BlackHole is already installed.",
    "Установка BlackHole доступна только на macOS.": "BlackHole can only be installed on macOS.",
    "Скачиваю BlackHole 2ch с existential.audio…": "Downloading BlackHole 2ch from existential.audio…",
    "Не удалось скачать BlackHole: %s": "Could not download BlackHole: %s",
    "Устанавливаю BlackHole (потребуется пароль администратора)…":
        "Installing BlackHole (an administrator password is required)…",
    "Установка BlackHole отменена или не удалась (код %s).": "BlackHole installation was cancelled or failed (code %s).",
    "BlackHole установлен. Перезапустите VirtualLive, если устройство не появилось в списке.":
        "BlackHole installed. Restart VirtualLive if the device does not appear in the list.",
    "Установка кабеля PipeWire доступна только на Linux.": "PipeWire cable installation is only available on Linux.",
    "Создаю виртуальный кабель PipeWire/PulseAudio «%s»…": "Creating the PipeWire/PulseAudio virtual cable “%s”…",
    "Записан %s": "Wrote %s",
    "Не удалось записать конфиг PipeWire: %r": "Could not write the PipeWire config: %r",
    "Кабель уже виден в pactl.": "The cable is already visible in pactl.",
    "systemctl --user restart %s: %s": "systemctl --user restart %s: %s",
    "Виртуальный кабель готов: выберите «%s» в VirtualLive и в игре/Discord.":
        "The virtual cable is ready: pick “%s” in VirtualLive and in the game/Discord.",
    "Виртуальный кабель «%s» создан. В приложении выберите его как выход, а в игре/Discord — как вход.":
        "Virtual cable “%s” created. Select it as output in the app and as input in the game/Discord.",
    "Виртуальный кабель «%s» создан. В приложении выберите его как выход, "
    "а в игре/Discord — как микрофон.":
        "Virtual cable “%s” created. Select it as output in the app and as the microphone in the game/Discord.",
    "Кабель пока не виден. Перезайдите в сессию или перезапустите PipeWire/PulseAudio.":
        "The cable is not visible yet. Log in again or restart PipeWire/PulseAudio.",
    "Кабель записан в конфиг, но ещё не виден. Перезапустите PipeWire/PulseAudio "
    "(или перезайдите в систему) и нажмите «Обновить».":
        "The cable is written to the config but not visible yet. Restart PipeWire/PulseAudio "
        "(or log in again) and click “Refresh”.",

    # ---- training quality labels (voice/train_manager.py QUALITY) ----
    "Быстрый тест": "Quick test",
    "≈10–25 мин на T4": "≈10–25 min on T4",
    "Хорошо (рекомендуется)": "Good (recommended)",
    "≈30–60 мин на T4": "≈30–60 min on T4",
    "Максимум": "Maximum",
    "≈1–2 ч на T4": "≈1–2 h on T4",
    "Своё число эпох": "Custom epoch count",
    "укажите сами": "set it yourself",

    # ---- faceswap/engine.py + webcam_live.py messages (log / progress / results) ----
    "Кодирование видео (H.264) и добавление звука…": "Encoding video (H.264) and adding audio…",
    "Загрузка фото-источника…": "Loading the source photo…",
    "Загрузка целевого фото…": "Loading the target photo…",
    "Поиск лиц и замена…": "Detecting faces and swapping…",
    "Сохранение результата…": "Saving the result…",
    "Готово: %d кадров за %.1f с (%.1f fps)": "Done: %d frames in %.1f s (%.1f fps)",
    "Фото: %s -> %s; лиц: %d; %.1f с; %s": "Photo: %s -> %s; faces: %d; %.1f s; %s",
    "Видео: %s; кадров %d; %.1f с; %.1f fps; детекция каждые %d; %s":
        "Video: %s; frames %d; %.1f s; %.1f fps; detect every %d; %s",
    "Камера остановлена: %d кадров, %.1f с, %.1f fps, свапов: %d":
        "Camera stopped: %d frames, %.1f s, %.1f fps, swaps: %d",
    "Камера не отдала ни одного кадра": "The camera produced no frames",
    "Камера запущена. q или ESC — выход.": "Camera started. q or ESC to exit.",
    "Подготовка камеры…": "Preparing the camera…",
    "Открытие виртуальной камеры…": "Opening the virtual camera…",
    "Обработка видео: кадр %s/%s": "Video processing: frame %s/%s",
    "На целевом фото не найдено лицо. Попробуйте другое фото или режим «Качественнее (640)».":
        "No face found in the target photo. Try another photo or the “Better (640)” mode.",
    "На фото-источнике не найдено лицо. Попробуйте другое фото (лицо крупнее, анфас, хороший свет).":
        "No face found in the source photo. Try another photo (larger face, front-facing, good light).",
    "На фото-источнике не найдено лицо. Попробуйте другое фото.":
        "No face found in the source photo. Try another photo.",
    "На фото-источнике не найдено лицо. Загрузите другое фото (анфас, лицо крупнее, хороший свет).":
        "No face found in the source photo. Load another photo (front-facing, larger face, good light).",
    "На фото-источнике не найдено лицо. Выберите другое фото, где лицо крупнее и лучше освещено.":
        "No face found in the source photo. Choose another photo where the face is larger and better lit.",
    "Видео не содержит кадров": "The video contains no frames",
    "Не удалось открыть видео: %s": "Could not open the video: %s",
    "Не удалось открыть видеокодер (VideoWriter)": "Could not open the video encoder (VideoWriter)",
    "Не удалось прочитать ни одного кадра видео": "Could not read a single video frame",
    "В видео не найдено лиц. Проверьте видео или режим детекции.":
        "No faces found in the video. Check the video or the detection mode.",
    "Не удалось сохранить итоговое видео": "Could not save the final video",
    "Не удалось прочитать изображение: %s": "Could not read the image: %s",
    "Не удалось прочитать целевое изображение: %s": "Could not read the target image: %s",
    "Не удалось сохранить результат: %s": "Could not save the result: %s",
    "Модели buffalo_l не найдены в %s. Скачайте модели во вкладке «Установка» (или распакуйте models/buffalo_l.zip в models/buffalo_l/).":
        "buffalo_l models not found in %s. Download models in the “Install” tab (or unpack models/buffalo_l.zip into models/buffalo_l/).",
    "Модель inswapper не найдена: %s": "inswapper model not found: %s",
    "Загрузка моделей (провайдеры: %s)…": "Loading models (providers: %s)…",
    "Модели загружены за %.1f с (детектор: %s)": "Models loaded in %.1f s (detector: %s)",
    "Загрузка GFPGAN-1024 (энхансер лица)…": "Loading GFPGAN-1024 (face enhancer)…",
    "GFPGAN загружен (%s)": "GFPGAN loaded (%s)",
    "Энхансер недоступен: %s": "Enhancer unavailable: %s",
    "Энхансер: ошибка (%s), кадр без улучшения": "Enhancer error (%s), frame left unenhanced",
    "gfpgan-1024.onnx не найден (%s). Скачайте его или отключите энхансер.":
        "gfpgan-1024.onnx not found (%s). Download it or disable the enhancer.",
    "Ландмарки 2d106: недоступны (%s); маска рта/лоб пропущены":
        "2d106 landmarks: unavailable (%s); mouth/forehead mask skipped",
    "Камера %d не найдена или занята другим приложением. Подключите камеру и попробуйте снова.":
        "Camera %d not found or busy in another application. Connect the camera and try again.",
    "Камера %d не найдена или занята другим приложением. Подключите физическую камеру и нажмите «Найти камеры».":
        "Camera %d not found or busy in another application. Connect a physical camera and click “Find cameras”.",
    "Установите/запустите OBS Studio 30+ (драйвер «OBS Virtual Camera») или выберите вывод «Превью в окне».":
        "Install/start OBS Studio 30+ (the “OBS Virtual Camera” driver) or choose the “Preview in window” output.",
    "Установите/запустите OBS Studio (виртуальная камера OBS) или выберите вывод «Превью в окне».":
        "Install/start OBS Studio (OBS virtual camera) or choose the “Preview in window” output.",
    "Виртуальная камера недоступна: %s": "Virtual camera unavailable: %s",
    "Виртуальная камера недоступна. %s": "Virtual camera unavailable. %s",
    "Виртуальная камера недоступна: %s. %s": "Virtual camera unavailable: %s. %s",
    "Виртуальная камера недоступна. %s Техническая причина: %s":
        "Virtual camera unavailable. %s Technical reason: %s",
    "Виртуальная камера: %s": "Virtual camera: %s",
    "pyvirtualcam не установлен: %s": "pyvirtualcam is not installed: %s",
    "виртуальная камера (v4l2loopback / OBS)": "virtual camera (v4l2loopback / OBS)",
    "Совет: чтобы OBS / Discord / игры видели заменённое лицо как веб-камеру, "
    "выберите «Виртуальная камера», а в приложении-получателе укажите камеру "
    "«OBS Virtual Camera». Нужен установленный OBS Studio (драйвер виртуальной камеры). "
    "На 4 ГБ GPU лицо обновляется ~2–4 раза/с, превью идёт плавно "
    "(трекинг LK + асинхронный свап).":
        "Tip: so OBS / Discord / games see the swapped face as a webcam, "
        "choose “Virtual camera” and in the receiving app pick the "
        "“OBS Virtual Camera” device. OBS Studio (with its virtual camera driver) is required. "
        "On a 4 GB GPU the face updates ~2–4 times/s; the preview stays smooth "
        "(LK tracking + async swap).",
    "Совет: чтобы OBS / Discord / игры видели заменённое лицо как веб-камеру, "
    "выберите «Виртуальная камера» (нужен OBS Studio с виртуальной камерой OBS), "
    "а в приложении-получателе укажите «OBS Virtual Camera». "
    "Если виртуальная камера недоступна — используйте «Превью в окне».":
        "Tip: so OBS / Discord / games see the swapped face as a webcam, "
        "choose “Virtual camera” (OBS Studio with the OBS virtual camera is required) "
        "and in the receiving app pick “OBS Virtual Camera”. "
        "If the virtual camera is unavailable, use “Preview in window”.",
    "Совет: для трансляции заменённого лица в Discord/OBS/игры выберите "
    "«Виртуальная камера» (нужен OBS Studio или v4l2loopback; в приложении-получателе "
    "укажите «OBS Virtual Camera» / устройство v4l2loopback). "
    "Если виртуальная камера недоступна — используйте «Превью в окне».":
        "Tip: to broadcast the swapped face to Discord/OBS/games, choose "
        "“Virtual camera” (OBS Studio or v4l2loopback required; in the receiving app "
        "pick “OBS Virtual Camera” / the v4l2loopback device). "
        "If the virtual camera is unavailable, use “Preview in window”.",
    "Установите OBS Studio (виртуальная камера OBS) или модуль v4l2loopback "
    "(например: sudo modprobe v4l2loopback video_nr=10 card_label=\"OBS Virtual Camera\" "
    "exclusive_caps=1) и выберите «Превью в окне», если камера недоступна.":
        "Install OBS Studio (OBS virtual camera) or the v4l2loopback module "
        "(e.g. sudo modprobe v4l2loopback video_nr=10 card_label=\"OBS Virtual Camera\" "
        "exclusive_caps=1) and choose “Preview in window” if the camera is unavailable.",

    # ---- faceswap/fs_tab.py: dynamic status / progress / log messages ----
    "Готово: заменено лиц — %d, %.1f с": "Done: faces swapped — %d, %.1f s",
    "Готово (Colab T4): заменено лиц — %d, %.1f с": "Done (Colab T4): faces swapped — %d, %.1f s",
    "Готово (Colab T4): %d кадров, %.1f с": "Done (Colab T4): %d frames, %.1f s",
    "Готово: %d кадров, %.1f с": "Done: %d frames, %.1f s",
    "Готово за %.1f с": "Done in %.1f s",
    "Готово (общий T4)": "Done (shared T4)",
    "Общий T4 недоступен (%s) — отдельная сессия faceswap":
        "Shared T4 unavailable (%s) — using a separate faceswap session",
    "Colab не смог обработать %s: %s": "Colab could not process %s: %s",
    "Colab T4 недоступна: %s — переключите «Где считать» на «Локально» и повторите.":
        "Colab T4 unavailable: %s — switch “Where to run” to “Local” and try again.",
    "Colab T4 недоступна или вернула ошибку. Переключите «Где считать» на "
    "«Локально» и повторите — локально работает без интернета и T4.":
        "Colab T4 is unavailable or returned an error. Switch “Where to run” to "
        "“Local” and try again — local mode works without internet and T4.",
    "Colab T4 · аккаунт %s": "Colab T4 · account %s",
    "Colab T4 общий · аккаунт %s": "Shared Colab T4 · account %s",
    "Colab T4 общий · подключение": "Shared Colab T4 · connecting",
    "Colab T4 · локально": "Colab T4 · local",
    "T4 уже поднята (голос RVC работает). Сервис замены лиц подключится "
    "к ней при первом запуске — вторая T4 не создаётся.":
        "T4 is already up (the RVC voice is running). The face-swap service will connect "
        "to it on first launch — no second T4 is created.",
    "Общий T4 сейчас не запущен — при первом запуске он будет поднят "
    "автоматически (1–3 мин), и голос RVC сможет работать на нём же. "
    "Если T4 недоступна, переключите на «Локально».":
        "The shared T4 is not running now — it will be brought up automatically on first "
        "launch (1–3 min), and the RVC voice can run on it too. "
        "If T4 is unavailable, switch to “Local”.",
    "T4 сейчас не запущена — при первом запуске сессия «faceswap» будет создана "
    "автоматически (1–3 мин). Если T4 недоступна, можно переключить на «Локально».":
        "T4 is not running now — on first launch the “faceswap” session will be created "
        "automatically (1–3 min). If T4 is unavailable, switch to “Local”.",
    "Colab T4 — ОБЩИЙ с голосовым ченджером: одна T4 и один туннель. "
    "Фото/видео уходят на неё и возвращаются готовыми; если голос RVC уже "
    "работает, вторая T4 не создаётся. Веб-камера всегда работает локально.":
        "Colab T4 is SHARED with the voice changer: one T4 and one tunnel. "
        "Photos/videos go there and come back ready; if the RVC voice is already "
        "running, no second T4 is created. The webcam always runs locally.",
    "Локально: %s на этом ПК. На небольшом GPU — медленнее; "
    "GFPGAN локально включайте только для фото.":
        "Local: %s on this PC. Slower on a small GPU; "
        "enable GFPGAN locally for photos only.",
    "Точность детекции: %s": "Detection accuracy: %s",
    "Где считать: %s": "Where to run: %s",
    "Улучшение лица (GFPGAN): %s": "Face enhancement (GFPGAN): %s",
    "Вывод камеры: %s": "Camera output: %s",
    "Найдено камер: %d (%s)": "Cameras found: %d (%s)",
    "Найдено камер: %d": "Cameras found: %d",
    "Физическая камера не найдена. В списке — виртуальная камера: "
    "она используется как источник-заглушка (в неё можно транслировать кадры "
    "из OBS или тестового скрипта). Для реальной камеры подключите её и нажмите "
    "«Найти камеры».":
        "No physical camera found. The list shows a virtual camera: it is used as a "
        "dummy source (you can stream frames into it from OBS or a test script). "
        "For a real camera, connect it and click “Find cameras”.",
    "Камеры не найдены. Подключите камеру и нажмите «Найти камеры» ещё раз. "
    "Можно продолжить работу с фото и видео.":
        "No cameras found. Connect a camera and click “Find cameras” again. "
        "You can keep working with photos and video.",
    "Виртуальная камера готова (%s). В OBS / Discord / игре выберите "
    "камеру «%s». Превью в этом окне тоже показывается.":
        "The virtual camera is ready (%s). In OBS / Discord / game pick "
        "the “%s” camera. The preview is also shown in this window.",
    "Виртуальная камера пока недоступна: %s Пока можно использовать «Превью в окне».":
        "The virtual camera is not available yet: %s You can use “Preview in window” meanwhile.",
    "Запуск камеры %d (%s)…": "Starting camera %d (%s)…",
    "Запуск камеры %d (%s)": "Starting camera %d (%s)",
    "Результат: %s": "Result: %s",
    "Не удалось прочитать изображение: %s (поддерживаются JPG, PNG, WEBP, BMP; HEIC/AVIF пересохраните в JPG)":
        "Could not read the image: %s (JPG, PNG, WEBP, BMP are supported; re-save HEIC/AVIF as JPG)",
    "Не удалось прочитать: %s": "Could not read: %s",
    "Загружаю фото: %s…": "Loading photo: %s…",
    "Лицо-источник загружено: %s (лиц: %d)": "Source face loaded: %s (faces: %d)",
    "Найдено лиц: %d": "Faces found: %d",
    "Лицо %d (%s px², %.2f)": "Face %d (%s px², %.2f)",
    "Целевое фото: %s — нажмите «Поменять лица»": "Target photo: %s — click “Swap faces”",
    "Целевое фото: %s. Теперь загрузите фото лица-источника слева (или выберите другое, если лицо не найдено).":
        "Target photo: %s. Now load a source face photo on the left (or choose another one if no face was found).",
    "Целевое видео: %s": "Target video: %s",
    "Видео: %s\n%s×%s · %.1f fps · кадров: %d · длительность: %s":
        "Video: %s\n%s×%s · %.1f fps · frames: %d · duration: %s",
    "Ошибка загрузки фото-источника: %s": "Could not load the source photo: %s",
    "На фото-источнике не найдено лицо: %s. Выберите фото, где лицо крупнее и не в профиль.":
        "No face found in the source photo: %s. Choose a photo where the face is larger and not in profile.",
    "Выбрано лицо-источник: %s": "Source face selected: %s",
    "Ошибка: %s": "Error: %s",
    "Ошибка камеры: %s": "Camera error: %s",
    "Камера: %.1f fps · вывод: %s · лицо обновляется ~2–4 раза/с":
        "Camera: %.1f fps · output: %s · face updates ~2–4 times/s",
    "Папка результатов: %s": "Results folder: %s",
    "Не удалось открыть папку: %s": "Could not open the folder: %s",
    "Веб-камера работает только локально — Colab для камеры не используется.":
        "The webcam runs locally only — Colab is not used for the camera.",
    "Поиск доступных камер (может занять несколько секунд)…":
        "Looking for available cameras (may take a few seconds)…",
    "[!] Внутренняя ошибка (%s): %s": "[!] Internal error (%s): %s",
    "[!] Ошибка: %s": "[!] Error: %s",

    # ---- catalog (titles / descriptions shown in install tab) ----
    "InsightFace inswapper 128 (замена лиц)": "InsightFace inswapper 128 (face swap)",
    "GFPGAN 1024 (улучшение лица, опционально)": "GFPGAN 1024 (face enhancement, optional)",
    "InsightFace buffalo_l (детекция лиц)": "InsightFace buffalo_l (face detection)",
    "Демо-голос Amelia": "Demo voice Amelia",
    "RVC v2, 48 кГц, база TITAN Medium, 216 эпох. Женский регистр (Alto). "
    "Устанавливается в библиотеку голосов и сразу доступен для смены голоса.":
        "RVC v2, 48 kHz, TITAN Medium base, 216 epochs. Female register (Alto). "
        "Installed into the voice library and immediately available for voice changing.",
}

# Derived reverse map (English -> Russian).  Built lazily so edits to RU_EN
# after import (tests) are picked up.
_EN_RU_CACHE: dict[str, str] = {}


def _reverse_map() -> dict[str, str]:
    global _EN_RU_CACHE
    if len(_EN_RU_CACHE) != len(RU_EN):
        rev: dict[str, str] = {}
        for ru, en in RU_EN.items():
            if en and en not in rev and en != ru:
                rev[en] = ru
        _EN_RU_CACHE = rev
    return _EN_RU_CACHE


def tr(ru: str, **fmt) -> str:
    """Translate a Russian literal: RU mode -> as-is, EN mode -> ``RU_EN``.

    ``fmt`` works with ``%``-style placeholders (``tr("Голос: %s", ...)``) or
    ``{name}``.  Unknown literals fall back to the Russian text so a missing
    entry never breaks the UI.  In RU mode the original literal is returned
    unchanged (formatting still applied).
    """
    lang = current_language()
    text = ru if lang == "ru" else RU_EN.get(ru)
    if text is None:
        return ru
    if fmt:
        try:
            if "{" in text:
                return text.format(**fmt)
            vals = tuple(fmt.values())
            return text % (vals[0] if len(vals) == 1 else vals)
        except Exception:  # noqa: BLE001
            return text
    return text


def is_ru() -> bool:
    return current_language() == "ru"


def is_en() -> bool:
    return current_language() == "en"


def trf(template: str, *args, **kwargs) -> str:
    """Translate a Russian ``%``-template, then format it: ``trf("Голос: %s", vid)``.

    Used by installer/driver log producers so that the *template* is translated
    before the runtime values are substituted (which keeps the log readable in
    both languages without touching every argument).
    """
    text = RU_EN.get(template, template) if current_language() == "en" else template
    if kwargs:
        try:
            return text % kwargs if "%(" in text else text.format(**kwargs)
        except Exception:  # noqa: BLE001
            return text
    if args:
        try:
            return text % (args[0] if len(args) == 1 else args)
        except Exception:  # noqa: BLE001
            return text
    return text


def external(text: str) -> str:
    """Best-effort translation of an already-formatted producer string.

    Installer/driver helpers build messages as Russian text; when they went
    through :func:`trf` they are already localised, otherwise this maps the
    exact literal (and cleans up a trailing ellipsis) when possible.
    """
    if not isinstance(text, str) or not text:
        return text
    if current_language() == "ru":
        return _reverse_map().get(text, text)
    if text in RU_EN:
        return RU_EN[text]
    stripped = text.rstrip("…").rstrip()
    if stripped in RU_EN:
        suffix = text[len(stripped):]
        return RU_EN[stripped] + suffix
    return text


# --------------------------------------------------------------------------- #
# Template-aware auto translation for legacy f-string messages
# --------------------------------------------------------------------------- #
# A lot of legacy UI code builds messages with f-strings ("Найдено лиц: %d").
# ``auto(text)`` matches such rendered strings against the RU->EN templates in
# RU_EN and substitutes the captured runtime values into the English template.
import re as _re  # noqa: E402

_SPEC_RE = _re.compile(r"%[-+0 #]*\d*(?:\.\d+)?[sdifr]|%%")
_AUTO_CACHE: dict = {"len": -1, "items": []}


def _spec_to_regex(spec: str) -> str:
    if spec == "%%":
        return "%"
    c = spec[-1]
    if c in "di":
        return r"(-?\d+)"
    if c == "f":
        return r"(-?\d+(?:\.\d+)?)"
    return r"(.+?)"  # %s / %r


def _compile_templates() -> list:
    if _AUTO_CACHE["len"] == len(RU_EN):
        return _AUTO_CACHE["items"]
    items = []
    for ru, en in RU_EN.items():
        if "%" not in ru:
            continue
        out = []
        specs = []
        pos = 0
        for m in _SPEC_RE.finditer(ru):
            out.append(_re.escape(ru[pos:m.start()]))
            spec = m.group(0)
            if spec == "%%":
                out.append("%")
            else:
                out.append(_spec_to_regex(spec))
                specs.append(spec)
            pos = m.end()
        out.append(_re.escape(ru[pos:]))
        if not specs:
            continue
        try:
            rx = _re.compile("^" + "".join(out) + "$", _re.S)
        except Exception:  # noqa: BLE001
            continue
        # English template with %s for every placeholder (values are strings)
        en_fmt = _SPEC_RE.sub(lambda m: "%%" if m.group(0) == "%%" else "%s", en)
        items.append((len(ru), rx, en_fmt, len(specs)))
    # longest templates first so specific messages win over generic ones
    items.sort(key=lambda t: -t[0])
    _AUTO_CACHE["len"] = len(RU_EN)
    _AUTO_CACHE["items"] = items
    return items


def auto(text: str) -> str:
    """Translate a rendered Russian message into the current language.

    In RU mode the text is returned unchanged.  In EN mode: exact RU_EN entry,
    else template match (``"Найдено лиц: 3"`` -> ``"Faces found: 3"``), else the
    original text.  Never raises.
    """
    if not isinstance(text, str) or not text or current_language() == "ru":
        return text
    if text in RU_EN:
        return RU_EN[text]
    for _ln, rx, en_fmt, n in _compile_templates():
        m = rx.match(text)
        if not m:
            continue
        try:
            vals = m.groups()
            if len(vals) == n:
                return en_fmt % vals
        except Exception:  # noqa: BLE001
            continue
    stripped = text.rstrip("…").rstrip()
    if stripped and stripped != text and stripped in RU_EN:
        return RU_EN[stripped] + text[len(stripped):]
    # last-resort: translate the *stable details* of a mixed "label: value"
    # message (separator ' | ' or '  |  ') so prefixes/values localise.
    for sep in ("  |  ", " | "):
        if sep in text:
            parts = text.split(sep)
            if len(parts) > 1:
                new = []
                changed = False
                for p in parts:
                    q = RU_EN.get(p)
                    if q is None:
                        q = RU_EN.get(p.strip())
                    if q is not None:
                        new.append(q)
                        changed = True
                    else:
                        new.append(p)
                if changed:
                    return sep.join(new)
    return text


def tr_pair(ru: str) -> tuple[str, str]:
    """Return ``(ru_text, en_text)`` for a literal (used by list mappings)."""
    return ru, RU_EN.get(ru, ru)


def translate_text(text: str) -> str:
    """Translate an already-rendered text in either direction (best effort)."""
    if not isinstance(text, str) or not text:
        return text
    if current_language() == "ru":
        return _reverse_map().get(text, text)
    return RU_EN.get(text, text)


def _widget_text(widget) -> str:
    try:
        val = widget.cget("text")
    except Exception:  # noqa: BLE001
        return ""
    return val if isinstance(val, str) else ""


def _set_widget_text(widget, text: str) -> None:
    try:
        widget.configure(text=text)
    except Exception:  # noqa: BLE001
        pass


def retranslate_tree(root, *, skip=("log", "log_box")) -> int:
    """Walk a Tk/CTk widget tree and translate every known literal in place.

    Handles labels/buttons (``text``), segmented buttons and option menus
    (``values`` list, keeping the current selection), and text variables bound
    to known literals.  Returns the number of widgets updated.  Used by the
    face-swap tab; the voice/install tabs keep explicit registries because
    their texts are built dynamically.
    """
    updated = 0
    stack = [root]
    seen = set()
    while stack:
        w = stack.pop()
        if id(w) in seen:
            continue
        seen.add(id(w))
        try:
            children = list(w.winfo_children())
        except Exception:  # noqa: BLE001
            children = []
        stack.extend(children)
        name = str(getattr(w, "_name", ""))
        if name in skip:
            continue
        cls = type(w).__name__
        try:
            if cls == "CTkSegmentedButton":
                vals = list(w.cget("values") or [])
                cur = w.get()
                new_vals = [translate_text(v) for v in vals]
                if new_vals != vals:
                    try:
                        w.configure(values=new_vals)
                    except Exception:  # noqa: BLE001
                        pass
                    cur2 = translate_text(cur)
                    if cur2 in new_vals:
                        try:
                            w.set(cur2)
                        except Exception:  # noqa: BLE001
                            pass
                    updated += 1
                continue
            if cls in ("CTkOptionMenu", "CTkComboBox"):
                vals = list(w.cget("values") or [])
                cur = w.get()
                new_vals = [translate_text(v) for v in vals]
                if new_vals != vals:
                    try:
                        w.configure(values=new_vals)
                    except Exception:  # noqa: BLE001
                        pass
                    try:
                        w.set(translate_text(cur))
                    except Exception:  # noqa: BLE001
                        pass
                    updated += 1
                continue
            if cls in ("CTkLabel", "CTkButton", "CTkSwitch", "CTkCheckBox",
                       "CTkRadioButton", "Label", "Button", "Checkbutton",
                       "Radiobutton", "TLabel", "TButton"):
                txt = _widget_text(w)
                if txt:
                    new = translate_text(txt)
                    if new != txt:
                        _set_widget_text(w, new)
                        updated += 1
                # buttons/labels may hold a StringVar via textvariable
                try:
                    tv = str(w.cget("textvariable") or "")
                except Exception:  # noqa: BLE001
                    tv = ""
                if tv:
                    try:
                        var = w.getvar(tv)
                        new = translate_text(var)
                        if new != var:
                            w.setvar(tv, new)
                            updated += 1
                    except Exception:  # noqa: BLE001
                        pass
        except Exception:  # noqa: BLE001
            pass
    return updated


__all__ = [
    "DEFAULT_LANGUAGE", "LANGUAGES", "LANGUAGE_LABELS",
    "TEXTS", "RU_EN", "t", "tr", "trf", "tr_pair", "external", "auto", "is_ru", "is_en",
    "translate_text", "retranslate_tree",
    "current_language", "load_language", "set_language", "toggle_language",
    "on_change", "off_change", "settings_path", "_reset_for_tests",
]
