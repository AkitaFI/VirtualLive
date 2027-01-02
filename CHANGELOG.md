# Changelog

All notable changes to VirtualLive are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
the project uses [Semantic Versioning](https://semver.org/).

## [1.3.2] — 2027-01-02

Исправление кэша проверки обновлений (найдено на установленном 1.3.0 при
выходе 1.3.1): при запуске в пределах 24 часов после проверки карточка
«Обновления» и уведомление в сайдбаре теперь показывают новую версию, а не
пустое состояние.

### Fixed

- **`updater.cached_update()` возвращает полный результат** — те же поля, что
  `check_for_update()`: `ok`, `cached=True`, `checked_at`, `auto` и (для
  неудачной проверки) `error`. Раньше кэшированный результат был без `ok`,
  поэтому при свежем 24-часовом кэше:
  * карточка «Установка → Обновления» показывала пустую строку состояния и
    пустые заметки релиза (кнопка «Скачать и установить» при этом была активна);
  * `_on_upd_report` считал кэшированный успех ошибкой и писал в лог
    «не удалось проверить обновления»;
  * `auto_check_startup()` при свежем кэше возвращал результат без `ok`, и
    сайдбар не показывал уведомление.
  Теперь `cached_update()` (и `auto_check_startup()` на свежем кэше) отдают
  полноценный результат; кэшированная ошибка сохраняет `ok=False` и текст
  ошибки.
- **Уведомление в сайдбаре при свежем кэше**: если автопроверка включена и в
  кэше (< 24 ч) есть новая версия, при старте сразу показывается уведомление
  и кликабельная версия в сайдбаре — без сетевого запроса и независимо от
  того, открывалась ли вкладка «Установка». При выключенном переключателе
  автопроверки уведомление не показывается (ручная кнопка работает).

### Tests

- `vl/smoke_updater.py`: +4 проверки (форма `cached_update()`,
  `auto_check_startup()` на свежем кэше без сети, сохранение `ok=False` +
  ошибки в кэше) — 31 проверка.

## [1.3.1] — 2027-01-02

Небольшое обновление к v1.3.0: дисклеймер и отчётность прямо в приложении,
корректная полоса проверки SHA-256, ограниченное переключение голоса на Colab.

### Added

- **Дисклеймер в приложении** (карточка «Установка → О программе»): строка
  «открытый код / нет сбора данных (телеметрии, аналитики, отчётов о падениях) /
  предоставляется „как есть“ без гарантий / вы сами отвечаете за использование
  и контент, сопровождающие ответственности не несут» — EN и RU, обновляется
  при смене языка. Ссылки на PRIVACY.md / NOTICE.md — рядом.
- **Отчётность из приложения**: кнопки «Сообщить об ошибке / идею…» (GitHub
  Issues с шаблонами), «Безопасность (приватный отчёт)» (SECURITY.md →
  Security Advisories), «Приватность и данные» (PRIVACY.md), «Лицензия и
  уведомления» (NOTICE.md). Ссылки: `vl/paths.py` (`ISSUES_URL`,
  `SECURITY_URL`, `PRIVACY_URL`, `NOTICE_URL`).

### Fixed

- **Полоса прогресса при проверке SHA-256**: загрузка теперь сообщает 100 % и
  начало проверки как `(0, размер)` — в UI отображается определённая полоса
  «Проверка · N%» вместо преждевременного перехода в неопределённый режим на
  80–90 %. То же для скачивания обновления (`vl/updater.py`):
  `sha256_file(..., progress=...)` с явным сигналом `(0, size)`.
- **Переключение голоса на Colab** (`voice/colab_runtime.py::switch_voice`)
  ограничено так же, как локальное: быстрый путь, если сервер уже на нужном
  голосе (без синхронизации и POST); синхронизация файлов с потолком
  `RVC_CLOUD_SYNC_TIMEOUT` (180 с); POST `/voice` с таймаутом
  `RVC_SWITCH_TIMEOUT` (45 с) и одним повтором; проверка результата по
  `/health` (потерянный ответ exec больше не выглядит как ошибка). Раньше был
  жёсткий POST 180 с × 3.
- **Автопроверка обновлений при выключенном переключателе**: после снятия
  галочки «Проверять обновления автоматически» устаревший кэш больше не
  показывает уведомление при открытии вкладки «Установка»; ручная кнопка
  «Проверить обновления» работает как прежде.
- Документация: README/README_RU («О программе»), `docs/DEV_SPEC.md`
  (карточка «О программе», дисклеймер, ссылки, контракт `switch_voice`).

### Changed

- `vl/smoke_updater.py`: +5 проверок (фаза проверки SHA-256 в прогрессе
  загрузки, дисклеймер EN/RU, кнопки-ссылки About, URL-адреса) — 28 проверок.
  UI-тест больше не зависит от фоновой автопроверки.

## [1.3.0] — 2027-01-02

Стабильность установки, запуск/переключение голоса без зависаний, автообновления
и управление Google-аккаунтами. Fresh-install путь (пустая папка → пакеты,
модели, голос, аккаунты) проверен end-to-end; исправлены найденные баги.

### Added

- **Автообновление** (`vl/updater.py`, карточка **«Установка → Обновления»**,
  уведомление в сайдбаре): проверка GitHub Releases (по умолчанию включена,
  не чаще раза в 24 ч, кэш в `cache/ui_settings.json`), переключатель
  «Проверять обновления автоматически», кнопка «Проверить обновления»,
  состояние «последняя версия / доступна vX.Y.Z / нет сети», заметки релиза,
  кнопка «Скачать и установить» (докачка в `cache/updates/`, проверка размера
  и SHA-256 по `SHA256SUMS.txt`, при несовпадении файл удаляется), «Страница
  релиза». На Windows скачанный установщик запускается только по нажатию
  (`/SILENT /SUPPRESSMSGBOXES /NORESTART`), приложение закрывается само;
  голоса, аккаунты, модели и настройки сохраняются. Linux/macOS: файл
  сохраняется, установка вручную. Ничего не устанавливается без нажатия.
- **Переключатель автообновлений в установщике Windows**: задача
  `autoupdate` (включена по умолчанию) пишет `cache/update_prefs.json`;
  при тихом обновлении существующая настройка сохраняется. UI-переключатель
  имеет приоритет; `VL_AUTO_UPDATE=0` отключает проверку.
- **Управление Google-аккаунтом** (`voice/tools/account_admin.py`, карточка
  «Установка → Управление Google-аккаунтом»): выбор аккаунта, **«Отозвать
  доступ Google»** (отзыв гранта на `oauth2.googleapis.com/revoke`, очистка
  локального токена, маркер «ожидает входа», профиль сохраняется для
  повторного входа) и **«Удалить аккаунт»** (подтверждение, best-effort отзыв
  и стоп сессии, удаление `voice/accounts/accountN`, переключение активного
  аккаунта на следующий; голоса/модели/настройки не трогаются). CLI:
  `account_admin.py list|revoke N|remove N`; `VL_ACCOUNTS_DIR` для тестов.
- **Публичные issue/PR-шаблоны** (`.github/ISSUE_TEMPLATE/`: `bug_report.yml`,
  `feature_request.yml`, `config.yml`; `.github/PULL_REQUEST_TEMPLATE.md`) —
  EN+RU, поля версии/ОС/компонента/шагов/логов, напоминание убрать токены и
  личные данные, приватная ссылка на Security Advisories для уязвимостей.
- **Документация**: разделы «Обновления», «Сообщение об ошибке»,
  «Лицензия, открытый код, данные и ответственность» и «Почему Google Диск не
  используется» в README/README_RU; раздел «Rust и Python: что где работает и
  сколько ресурсов ест»; `PRIVACY.md` — «No data collection / no telemetry» и
  «Responsibility for use»; `NOTICE.md` — отказ от гарантий/ответственность;
  `SECURITY.md` — обновления, управление аккаунтами, ответственность
  пользователя; `THIRD_PARTY.md` — GitHub Releases API (апдейтер);
  `DEV_SPEC.md` — контракты апдейтера, `account_admin`, установщика и
  шаблонов; `CONTRIBUTING.md` — новые smoke-тесты и шаблоны.

### Fixed

- **Таймауты и зависания при смене голоса**: локальный RVC-сервер теперь
  выбирает **DirectML** (CUDA → DML → CoreML → CPU; `RVC_PROVIDERS`/
  `RVC_DEVICE`/`RVC_THREADS`), кэширует базовые ONNX-сессии между голосами
  (переключение ≈3–5 с вместо ≈10 с), кэширует fp32-строки индекса
  (поиск ≈75 мс вместо 350–540 мс), прогревает новый голос до подмены и
  отдаёт `/health` с полями `switching`/`switch_target`/`switch_phase`; второе
  нажатие во время загрузки не запускает вторую загрузку (последний выбор
  побеждает), ошибки и таймауты показываются в статусе/логе.
- **`/health` больше не блокируется на время переключения** (кроме короткого
  GIL-всплеска инициализации DirectML ≤~2 с; watchdog учитывает
  `switching`/`RVC_SWITCH_GRACE` и не уходит в failover).
- **Настройки не подвешивают UI**: `POST /config` уходит в фоновый
  coalescing-воркер (последнее значение побеждает), `_job` синхронизируется
  сразу (смена микрофона/выхода не откатывает громкость/шумодав), лишние
  перезапуски клиента убраны.
- **Гонки Start/Stop**: поколение запуска (`_run_gen`) не даёт старому
  `_run` перезаписать новый; очистка «зависших» клиентов вынесена в
  фон (ограниченное ожидание), Stop→Start больше не убивает новый клиент.
- **Облачное переключение голоса** (`train_manager.sync_and_switch_voice`):
  ограниченный таймаут (45 с, `RVC_SWITCH_TIMEOUT`), проверка готовности
  `/health`, повтор, этапные логи и тайминги; быстрый путь, если сервер уже
  на нужном голосе.
- **Установка/обновление поверх существующей версии больше не стирает голоса**:
  `VirtualLive.iss` исключает `voice\voices\voices.json` из рекурсивного
  копирования и ставит реестр только при первой установке
  (`onlyifdoesntexist`); `build.ps1` пишет реестр без BOM; чтение реестра
  (`voices.py`, `colab_runtime.py`, `local_rvc_up.py`, `server_streaming.py`)
  терпимо к BOM. macOS `install.command` и Linux `install.sh` сохраняют
  пользовательские данные при обновлении.
- **Установка задач вкладки «Установка»**: `i18n.t()` принимает позиционные
  аргументы — завершение задач (модели/голос/драйверы) больше не падает с
  `TypeError` после `_set_busy(False)`, поэтому отчёт обновляется, голос
  появляется в списке, а повторная установка не создаёт дубль голоса.
- **`login_helper.py`** отклоняет `--account` вне 1..9999 (раньше создавал
  `account0` и открывал вход).
- **Карточка «Управление Google-аккаунтом»** заполняется сразу после отчёта
  (селектор, звёздочка активного, кнопки), включая аккаунты «ожидает входа»
  без токена; после отзыва/удаления список и активный аккаунт обновляются.
- **Автопрокрутка/закрытие при обновлении**: закрытие приложения после запуска
  установщика не срабатывает, если хук закрытия заменён/устарел.
- **Установщик**: обновлены `install_info_ru.txt`/`install_after_ru.txt`
  (обновления, управление аккаунтом, задача автопроверки).

### Changed

- Локальный запуск голоса: DirectML вместо CPU по умолчанию на Windows
  (быстрее в реальном времени: чанк 0.5 с ≈480–550 мс против ≈1300 мс на CPU),
  первый холодный старт с DML дольше (≈16 с до готовности); CPU остаётся
  запасным вариантом (`RVC_PROVIDERS=CPUExecutionProvider`).
- `vl/shell.py`: клик по версии в сайдбаре открывает «Установку» и запускает
  проверку обновлений; при доступном обновлении показывается уведомление.
- README/README_RU: «первый запуск» и «обновления» отражают новую карточку,
  задачу установщика и сохранение данных; добавлено честное объяснение, что
  Google Диск не используется для передачи голосов/приложения (SSH-туннель и
  локальные файл-серверы 19000/19002), а Drive-разрешение убрано.
- `voice/tools/smoke_oauth_scopes.py`, новый `vl/smoke_updater.py`,
  `voice/tools/smoke_voice_switch.py`, `voice/tools/smoke_accounts_admin.py` —
  регрессионные проверки.

## [1.2.0] — 2027-01-01

### Face swap: real Deep-Live-Cam pipeline

Замена лиц в VirtualLive переведена на **настоящий пайплайн Deep-Live-Cam 2.2**
(upstream `hacksider/Deep-Live-Cam`, коммит
`70f36094eed3e32117e770290be22a226e3c6`, AGPL-3.0): его модули обработки
вендорены в `faceswap/dlc/` и доработаны для VirtualLive. **Лицензия проекта
сменилась с GPL-3.0 на AGPL-3.0** для совокупной работы начиная с версии,
впервые включающей этот код (см. `NOTICE.md`, `THIRD_PARTY.md`).

### Added

- **Вендоренный Deep-Live-Cam 2.2 в `faceswap/dlc/`** (AGPL-3.0): модули
  `face_analyser`, `face_swapper`, `face_enhancer`, `face_masking`,
  `live_face_tracker`, `model_downloader`, `utilities`, `gpu_processing`,
  `onnx_optimize`, `platform_info`, `processors/frame` (`core`, `_face_blend`,
  `_onnx_enhancer`), `globals`, `paths`, `typing`; без PySide6-UI, upstream
  `core.py`, metadata и тестов. Текст лицензии upstream — `faceswap/dlc/LICENSE`
  (байт-в-байт), список изменений — `faceswap/dlc/README.md`.
- **Интеграция `faceswap/dlc_bridge.py`**: планировщик/мост между VirtualLive и
  `dlc.modules.*` (пути к моделям `faceswap/models`, ffmpeg из
  `imageio-ffmpeg`, настройки из UI, выбор самого крупного лица / всех лиц,
  опции маски, лба, рта, Poisson, прозрачности, резкости, интерполяции и
  GFPGAN-1024). Пайплайн используется для фото/видео/веб-камеры и в общем
  сервисе Colab T4 (`fs_service.py`), переиспользуя уже загруженные
  InsightFace-анализатор и inswapper (`share_resources`).
- **Colab-бандл `faceswap/dlc_bundle.zip`**: собирается по требованию
  (`ensure_fs_bundle()` в `voice/colab_runtime.py`), отправляется в рантайм
  пользователя и распаковывается в `/content/faceswap/` (`dlc_bridge.py` +
  `dlc/modules/...`); модели в бандл не входят.
- **Legacy-режимы маски**: прежний собственный «DLC look» (`faceswap/dlc_look.py`
  и `blending.py`) остаётся доступен как режимы маски «Мягкая (наша)»,
  «Мультибэнд», «InsightFace» — для сравнения и запасного варианта.
- **Безопасность (аудит)**:
  - порт 19000 теперь **ограниченный read-only файловый сервер**
    `voice/pc_file_server.py` с allowlist вместо `python -m http.server
    --directory <app>`: `voice/accounts/**` (OAuth-токены, keyring, e-mail),
    логи, кэш и произвольные файлы больше не отдаются (404); поддерживаются
    `Range`/`HEAD`, zip-slip/обходы путей отклоняются;
  - RVC-сервер на Colab слушает `127.0.0.1` по умолчанию (было `0.0.0.0`),
    `colab_bootstrap.py` передаёт `--host 127.0.0.1`; LAN-режим — только
    явным `--host 0.0.0.0` / `RVC_HOST`;
  - `vl/downloads.py` принимает только `http(s)://` (отклоняет `file://` и др.);
  - проверка членов архивов перед распаковкой (`installer._extract_buffalo`,
    `colab_bootstrap.unzip_pack`, `fs_bootstrap.ensure_models`);
  - legacy `colab_worker.py`: `os.system` заменён на `subprocess.run([...])`.
- **Документация и лицензирование**:
  - корневой `LICENSE` заменён на полный текст **AGPL-3.0** (идентичен
    `faceswap/dlc/LICENSE`); новый `NOTICE.md` — происхождение DLC, переход
    GPL-3.0 → AGPL-3.0, обязанности AGPL, модели не входят в лицензию;
  - `THIRD_PARTY.md` — раздел о вендоренном DLC, список модулей и изменений,
    AGPL-последствия для GPL-проекта, сеть/телеметрия, модели, совместимость
    GPL-2.0/AGPL-3.0;
  - `README.md` / `README_RU.md` — замена лиц теперь на пайплайне DLC 2.2,
    legacy-режимы маски, бейдж/раздел лицензии AGPL-3.0, третьи стороны;
  - `docs/DEV_SPEC.md` — раздел о `faceswap/dlc/`, `dlc_bridge.py`, legacy
    fallback, моделях, Colab-бандле и обязанностях контрибьюторов;
  - `PRIVACY.md` (новый) и `SECURITY.md` — вендоренный сторонний код,
    отсутствие телеметрии, единственное сетевое обращение — загрузчик моделей
    при отсутствии файла; бэкпорт security-фиксов из upstream; сетевые
    ограничения (19000 allowlist, loopback-серверы);
  - `CONTRIBUTING.md` — лицензия AGPL-3.0 и правила для `faceswap/dlc/`.
- **Модели не распространяются**: `inswapper_128.onnx`, `buffalo_l`,
  `gfpgan-1024.onnx` по-прежнему не входят в репозиторий/сборку и не покрыты
  AGPL-3.0; скачиваются в `faceswap/models` из первоисточников и подчиняются
  условиям InsightFace (некоммерческие исследования).
- **Linux: виртуальный кабель и Rust-клиент**: PipeWire-конфиг с
  `Audio/Sink` (видимый `VirtualLive_Cable` + monitor), проверка реального
  устройства в `virtual_cable_state()`, а `_start_client` в WSL/Linux
  сопоставляет PulseAudio/PipeWire имена устройств с ALSA-PCM `pulse` +
  `PULSE_SINK`/`PULSE_SOURCE`. Инструмент `voice/tools/smoke_linux_audio.py`.
- **OAuth только для Colab**: запрашиваются ровно `openid`,
  `userinfo.email`, `colaboratory` (Drive/profile/cloud-platform убраны),
  карточка «Google permissions check» в Install tab с флагами старых грантов и
  кнопкой «Reconnect Google (Colab only)» (revoke-first), `oauth_scopes.py` /
  `oauth_inspect.py`, тест `voice/tools/smoke_oauth_scopes.py`.
- **Голоса**: все 5 голосов обучены до **250 эпох** (best-checkpoint),
  установлены в приложение и проверены конвертацией.

### Changed

- **Лицензия проекта: GPL-3.0 → AGPL-3.0** для совокупной работы (VirtualLive +
  вендоренный DLC). Репозиторий остаётся публичным, полный исходный код
  доступен; старые релизы (≤ v1.1.1) остаются под GPL-3.0.
- **Замена лиц** использует реальный код DLC 2.2 (InsightFace `buffalo_l`,
  `inswapper_128`, GFPGAN-1024, live-трекер, видео-пайплайн в памяти через
  FFmpeg) вместо только собственной реализации «по мотивам». GPEN-BFR,
  NSFW-фильтр и face-mapping (`map_faces`) в VirtualLive **не используются**
  (мёртвые ветки upstream остались в вендоренных файлах).
- **Подпись/описание лицензии в установщиках и UI**: `install_info_ru.txt`,
  Linux/macOS-скрипты, `Info.plist`, «О программе» — AGPL-3.0 + DLC;
  `NOTICE.md`/`PRIVACY.md` кладутся в сборки всех ОС.

### Fixed

- **DLC-пайплайн реально подключён** к фото/видео/веб-камере и общему
  Colab-сервису (ранее `dlc_bridge` не вызывался из `engine`/`webcam_live`/
  `fs_service`); опции look применяются в каждом кадре, «самое крупное лицо»
  выбирается по площади bbox, GFPGAN получает 2d106-лендмарки, счётчики свапов
  в веб-камере считаются по фактическому изменению кадра, а не по identity
  массива.
- **Веб-камера**: `smoke_webcam_virtualcam` больше не теряет окно из-за
  запуска таймера до загрузки модели; DLC live-путь корректно сбрасывает
  временное состояние при потере лица.
- **Colab**: `fs_service` сам доустанавливает `certifi`/`tqdm` для DLC;
  `shared_backend` поднимает файловый сервер и собирает DLC-бандл перед
  bootstrap; `smoke_train_resume` проверяет новый файловый сервер.
- **Тренировка**: все 5 голосов — 250 эпох, best checkpoint
  (180/250/180/250/156), `verify_250` подтверждает конвертацию и совпадение
  SHA-256 в репозитории и установленном приложении.
- **OAuth**: исправлен Py3.11-баг чтения plaintext-keyring в `oauth_inspect`
  (`RawConfigParser.read(errors=...)` → `read_file`); старые токены
  проверяются и помечаются, но продолжают работать.

## [1.1.1] — 2026-12-31

Исправление портативности: после установки приложения в другую папку (или на
другой компьютер) команда входа в Google Colab и работы с T4 теперь находится
корректно на Windows, Linux и macOS.

### Fixed

- **`colab-cli` после установки/переноса приложения.** Pip-обёртки
  (`runtime/python/Scripts/colab.exe` на Windows, `runtime/python/bin/colab` на
  Linux/macOS) зашивают внутрь абсолютный путь к интерпретатору *машины сборки*
  (`C:\Users\...\VirtualLive\runtime\python\python.exe`,
  `/home/runner/work/.../python3`). На компьютере пользователя такого пути нет,
  поэтому `colab.exe` молча завершался с кодом 1, и вход в Colab / создание T4
  не работали (проверка окружения при этом показывала «colab-cli найден»).
  Теперь `voice/colab_runtime.py` один раз проверяет каждый найденный
  запускатор (`--help`) и при поломке автоматически переходит на
  **модульный режим**: `<runtime-python> -c "from colab_cli.cli import main;
  main()"` — он не зависит от пути установки и работает на всех трёх ОС.
- `faceswap/colab_backend.py` использует полную команду `colab_command()`
  (а не только путь к exe), поэтому отдельная T4-сессия для замены лиц тоже
  работает при модульном режиме.
- `vl/installer.py`: проверка «Colab CLI» во вкладке «Установка» теперь
  использует `colab_ready()` — реальную проверку запуска, а не наличие файла.
- `voice/tools/smoke_voice_tab.py`: проверка colab/ssh теперь убеждается, что
  найденный запускатор действительно запускается.
- Новая диагностика `colab_runtime.install_info()`: какой запускатор выбран,
  какие проверены и почему.

## [1.1.0] — 2026-12-31

Второй публичный релиз: двуязычный интерфейс (English по умолчанию + русский),
монохромный «стеклянный» дизайн в стиле iOS 26, анимации и ETA загрузок,
MCP-сервер для озвучки голосом ИИ, устойчивое обучение голосов с
чекпоинтами между машинами, исправления CI для macOS/Linux и автоматизация
выпуска релизов.

### Added

**Интерфейс (EN/RU, монохром, анимации)**

- `vl/i18n.py`: английский язык **по умолчанию** и русский в один клик;
  переключатель `EN | РУ` в боковой панели, мгновенная перерисовка всех
  вкладок и строки статуса, сохранение выбора в `cache/ui_settings.json`
  (`VL_LANG` / `VL_UI_SETTINGS` для переопределения). Переведены оболочка,
  вкладка «Установка», «Голос», «Замена лиц», диалоги обучения и импорта,
  сообщения установщика и драйверов.
- `vl/theme.py` + `vl/widgets.py`: чёрно-белая палитра (без фиолетового и
  бирюзового), «стеклянные» карточки, круглые кнопки-пилюли с плавным
  hover-переходом, сегментированные переключатели, поле ввода, спиннер,
  плавная полоса прогресса с шиммером, слайд-анимация вкладок.
- Загрузки во вкладке «Установка» показывают **процент, скорость и оставшееся
  время** (`осталось ~18 с` / `~18 s left`), неопределённый прогресс —
  анимированной полосой; отмена загрузки; прогресс обучения — с ETA.
- `vl/smoke_shell_tabs.py`: headless-дымовой тест оболочки (3 вкладки, EN по
  умолчанию, живое переключение RU/EN, персистентность, ETA, отсутствие
  «Mimicore», монохромная палитра, опциональные скриншоты).

**MCP-сервер (`mcp/`)**

- `mcp/virtuallive_mcp.py` (stdio JSON-RPC 2.0, только стандартная библиотека):
  инструменты `list_voices`, `voice_status`, `convert_audio`, `speak`
  (текст → TTS Windows SAPI / macOS `say` / Linux `espeak-ng` → RVC-голос →
  WAV/MP3), `set_default_voice`, `stop_playback`.
- Локальная конвертация через `voice/rvc_onnx.py` (DirectML → CUDA → CPU),
  fallback на запущенный локальный RVC-сервер (`POST /convert`), авто-подбор
  высоты тона под голос, кэширование моделей, MP3/WAV.
- `mcp/README.md` (RU + EN): подключение Claude Desktop, Cursor, DeepSeek
  Harness; `mcp/smoke_mcp.py` (14 проверок), `mcp/example_client.py`.
- Раздел MCP добавлен в `README_RU.md` и `README.md`.

**Обучение голосов: устойчивость и продолжение на другой машине**

- Чекпоинты обучения синхронизируются на ПК: `rvc_upload_server.py` получил
  `POST/GET /train_ckpt?job_id=..&name=..` (поколения `gen<epoch>_<step>__G/D/w.pth`
  + `manifest.json`, атомарная запись, очистка старых поколений); `train_runner.py`
  перед стартом подтягивает последний полный чекпоинт с ПК и продолжает
  обучение на новой T4 после обрыва/смены аккаунта; загрузка — через `curl`
  (исправлен обрыв больших файлов) с fallback на `http.client`.
- `train_manager.py`: обнаружение потерянной T4/сессии и автоматическое
  восстановление (другой аккаунт, повторный setup при необходимости, перезапуск
  того же job с продолжением с чекпоинта), ограниченные попытки с backoff,
  отмена пользователем всегда приоритетна; русские сообщения в логе.
- `voice/train/mimicore_train.py` → `standard_train.py`; все упоминания
  стороннего бренда заменены на «стандарт»/«standard» (код, интерфейс, доки).
- `voice/tools/smoke_train_resume.py`: 8 проверок (приёмник/статика чекпоинтов,
  resume на «новой VM» с фейковым тренером, старое поколение, решения о
  восстановлении, проводка аргументов).

**Сборка, CI и релизы**

- `scripts/cut_release.py` — выпуск новой версии одной командой: поднимает
  версию в коде, упаковке, MCP и документации, коммитит, ставит тег и пушит;
  push тега `vX.Y.Z` запускает сборку и публикацию нового релиза.
- `scripts/release_notes.py` — заметки релиза генерируются из `CHANGELOG.md`
  и публикуются в GitHub Release автоматически.
- `scripts/upload_data_assets.py` + шаг в workflow: общие данные
  (`vl-base-models.zip`, `voice-demo.zip`) автоматически прикрепляются к
  каждому новому релизу (с проверкой SHA-256), поэтому вкладка «Установка»
  всегда находит их по тегу текущей версии.
- CI: `ISCC_PATH` (массив из одного элемента), извлечение payload в Linux
  сборке, macOS — отказ от `pyobjc-framework-AVFoundation` (падал импорт
  `libswiftCoreMedia`), `--arch x64` для macOS, раннер `macos-15` для arm64,
  `macos-15-intel` для x64; исправлена сборка/публикация всех платформ и
  `SHA256SUMS.txt`.
- Новые иконки приложения (монохромный логотип) для Windows/macOS/Linux;
  схема работы приложения (`docs/architecture.jpg`) в README.

### Fixed

- `VoiceTab`, `FaceSwapTab`, `VirtualLiveShell`: дублирующиеся аргументы
  `height/corner_radius/font` в виджетах CustomTkinter, `CTkOptionMenu` без
  неподдерживаемых `border_*`, `_show_error` с ключом `{name}`.
- `voice/voice_tab.py`: корректные `@staticmethod` для `_mode_label`.
- Сборка macOS: `build.sh --arch x64` (алиас `x86_64`), зависимости камер без
  `pyobjc`; Linux: распаковка payload в tar.gz.
- Сборка Windows: молчаливый режим установщика (`WizardSilent`) не показывает
  диалоги и не перезагружает компьютер; пустой реестр голосов в сборке.

### Notes

- Обучены и проверены 5 голосов (4 женских и 1 мужской, 250/150 эпох, TITAN
  Medium, 48 кГц): локальные голоса пользователя, в репозиторий и установщик
  не входят. Демо-голос «Amelia» по-прежнему доступен в `voice-demo.zip`.
- Windows: установщик собран и проверен локально; macOS/Linux — собраны в CI,
  на реальном железе не запускались (см. «Статус платформ»).

## [1.0.0] — 2026-12-30

First public release: one desktop app for real-time voice conversion and face
swap, with shared Colab T4 support, a built-in installer tab, and installers
for Windows, Linux and macOS.

### Added

**Unified application**

- Single entry point `app.py` and dark shell (`vl/shell.py`) with three tabs:
  **Голос** (Voice), **Замена лиц** (Face swap), **Установка** (Install).
  Tabs are created lazily and embeddable (`VoiceTab`, `FaceSwapTab`,
  `InstallTab`), share one window and shut down cleanly.
- **Install tab** (`vl/install_tab.py`, `vl/installer.py`, `vl/drivers.py`,
  `vl/downloads.py`, `vl/catalog.py`): environment check, virtual-cable
  drivers, base voice models, face-swap models, voice catalog/import/URL,
  Colab accounts sign-in, diagnostics, about/license/paths.
- Download manager with progress, cancel, resume (HTTP Range), size/SHA-256
  checks, safe ZIP extraction (path-traversal protection) and retries.
- Download catalog (`vl/catalog.py`) as the single source of URLs/sizes/hashes
  for `vl-base-models.zip`, `voice-demo.zip`, face models and drivers;
  overridable via `VL_RELEASE_BASE` / `VL_CATALOG_FILE`.

**Voice (RVC v2, ONNX)**

- Real-time voice conversion: mic → Rust streaming client (`rvc-client`) or
  Python client (`voice/client_rvc.py`) → RVC server (Colab T4 or local) →
  virtual audio cable.
- Cross-platform Colab runtime (`voice/colab_runtime.py`): per-account isolated
  profiles (`voice/accounts/accountN`), OAuth login helper
  (`voice/tools/login_helper.py`), T4 bring-up with retries, SSH tunnel,
  bootstrap over the reverse tunnel (scripts, base models and the selected
  voice are pulled from the PC's static server at `127.0.0.1:19000`; no
  hard-coded voice id and no hard-coded cloud-pack zip required).
- Local voice server (`voice/local_rvc_up.py`, port 8767) as a fallback and
  fast path; Windows uses DirectML (`onnxruntime-directml`), Linux/macOS
  `onnxruntime` (CUDA/CoreML where available), CPU always works.
- **Watchdog / auto-reconnect** (`voice/watchdog.py`,
  `voice/voice_tab.py`): while voice is running, `/health` and the tunnel are
  probed every ~15 s; 3 consecutive failures (not caused by the Stop button)
  close the tunnel, mark the account, bring up a new T4 (or another account),
  re-sync scripts/models/voice and restart the client automatically. A dead
  client is restarted (bounded retries, counter resets after a stable run).
  Manual Stop or window close never auto-reconnects.
- Voice library (`voice/voices.py`): import RVC/standard `.zip` or folders,
  registry `voice/voices/voices.json` (empty by default), demo voice from the
  release, delete, rename, default voice.
- Voice training (`voice/voice_ui.py`, `voice/train_manager.py`): record from
  mic/files/folder, prepare a 48 kHz dataset, train RVC v2 on the Colab T4,
  poll progress, import the finished voice automatically.
- Voice UI: device pickers (mic / virtual cable / monitor), pitch, index
  rate, gain, AGC, noise suppression, gate, autotune options, live log,
  "hear myself" monitoring.

**Face swap (InsightFace inswapper_128, ONNX)**

- Photo, video and webcam face swap in one tab; source-face and target
  selection, largest/all faces, detection size, face index.
- **DLC-look** (`faceswap/dlc_look.py`): soft DLC mask, forehead mask, mouth
  mask ("keep my mouth"), Poisson seamless blend, opacity, sharpness, LAB
  colour matching, temporal interpolation, optional GFPGAN-1024 enhancement.
  Independent implementation, no DLC code.
- Shared-T4 service (`faceswap/fs_service.py`) co-located with the RVC server
  on the same Colab runtime (port 8766, proxied as `/fs/*` through the RVC
  server); shared backend (`faceswap/shared_backend.py`) uses the same T4,
  tunnel and account as voice. Local backend (`faceswap/engine.py`) works
  without Colab.
- Webcam live pipeline (`faceswap/webcam_live.py`): tracking, async swap,
  preview window and OBS Virtual Camera / v4l2loopback via `pyvirtualcam`
  (best effort), camera enumeration per OS.
- Cross-platform engine: providers per OS, per-OS camera backends, ffmpeg via
  `imageio-ffmpeg`, outputs/logs under `faceswap/`.

**Platform integration**

- Windows: Inno Setup 6 installer (Russian + English) into
  `%LOCALAPPDATA%\Programs\VirtualLive`, desktop/Start-menu shortcuts, launch
  after install, uninstall entry; VB-Cable is **not bundled** — when not
  already installed, the official package is downloaded from vb-audio.com and
  installed by the author's elevated setup, followed by a reboot prompt
  (`shutdown /r /t 10`); an existing VB-Cable installation is detected
  (registry / Program Files) and left untouched with no reboot prompt.
- Rust launcher `VirtualLive.exe` (`packaging/launcher-rs`): GUI subsystem, no
  console, runs `runtime\python\pythonw.exe app.py <args>` from its own
  directory, forwards the exit code, native message box if runtime/app is
  missing.
- macOS: `VirtualLive.app` bundle (shell launcher → bundled
  `runtime/python/bin/python3`, `Info.plist`, `.icns`), zip and `.dmg` with
  «Установить VirtualLive.command» (copies to `~/Applications`, Desktop
  shortcut, ad-hoc codesign); BlackHole 2ch installed from the Install tab.
- Linux: `VirtualLive-1.0.0-linux-x64.tar.gz` with `install.sh` (installs to
  `~/.local/share/VirtualLive`, menu + Desktop entries, PipeWire/PulseAudio
  `VirtualLive_Cable` null-sink, launch) and `VirtualLive-1.0.0-linux-amd64.deb`
  (`/opt/virtuallive` + `/usr/bin/virtuallive` first-run copy wrapper).
  `scripts/linux_virtual_cable.sh` sets up the null-sink, PulseAudio fallback
  and autostart.
- CI: `.github/workflows/release.yml` builds Windows installer, Linux tar.gz +
  deb and macOS arm64/x64 dmg + zip on `v*` tags or manual dispatch, uploads
  them to the GitHub Release (never touching `vl-base-models.zip`,
  `voice-demo.zip` or other existing assets) and publishes a merged
  `SHA256SUMS.txt`.
- Runtime staging: `packaging/windows/stage-runtime.ps1` and
  `packaging/stage-runtime-unix.sh` build the bundled runtime from
  python-build-standalone 3.11.18 (20261215) + pinned requirements +
  `rvc-client`; requirements are split into `base.txt`, `win.txt`,
  `linux.txt`, `mac.txt`, `colab.txt` with a verification matrix in
  `packaging/requirements/README.md`.
- Branding: generated `assets/virtuallive.png`, `virtuallive_256.png`,
  `virtuallive.ico` (16–256) and `virtuallive.icns`, used by the installer,
  shortcuts, `.desktop`, `Info.plist` and the launcher exe.

**Documentation**

- `README_RU.md` (primary) and `README.md` (English): features, requirements,
  per-OS installation, first-run Install tab, voice/face-swap usage, voice
  training, Colab accounts and auto-reconnect, privacy, honest platform status
  and limitations, building from source, troubleshooting, licenses.
- `THIRD_PARTY.md` (components, models, licenses, non-commercial InsightFace
  terms, DLC/AGPL reference-only, VB-Cable/BlackHole not bundled),
  `SECURITY.md`, `CONTRIBUTING.md`, this changelog, `docs/DEV_SPEC.md`.
- Release assets documented: `VirtualLive-Setup-1.0.0.exe`,
  `VirtualLive-1.0.0-linux-x64.tar.gz`, `VirtualLive-1.0.0-linux-amd64.deb`,
  `VirtualLive-1.0.0-macos-arm64.dmg`/`.zip`,
  `VirtualLive-1.0.0-macos-x64.dmg`/`.zip`, `SHA256SUMS.txt`,
  `vl-base-models.zip` (~262 MB), `voice-demo.zip` (~127 MB).

### Changed

- Renamed/reorganised old modules into the unified product: `wincolab.py` →
  `voice/colab_runtime.py`, `win_login.py` → `voice/tools/login_helper.py`,
  `rvc-cloud` → `voice`, `faceswap/ui.py` → `faceswap/fs_tab.py`; UI strings
  now say «VirtualLive — голос» / «VirtualLive — замена лиц» /
  «VirtualLive · Установка».
- `faceswap/requirements.txt` now uses OS markers and pins; packaging
  requirements are the source of truth for CI/runtime builds.
- Removed personal defaults: no hard-coded `rvc_voice`, no bundled accounts,
  no `tmpfiles.org` mirrors, no personal paths in code/UI.
- Auto mode falls back to local voice inference when no Colab T4 is available
  (and reports it honestly instead of claiming an error code).

### Fixed

- Base models/voice are transferred to the Colab runtime over the tunnel
  instead of requiring a pre-built `RVC-Voice-Cloud-Pack.zip`.
- Multi-account Colab isolation and token detection across Windows/macOS/Linux
  keyring paths.
- Safe ZIP extraction, download resume and SHA-256 checks for large assets.
- Unicode/cyrillic paths for photo/video I/O on Windows
  (`imread_unicode`/`imwrite_unicode`) and Tk dialogs.
- Face-swap shared backend no longer uses a hard-coded account order; it uses
  the account registry order and the same account as voice.

### Known limitations

- **Windows** is the only platform tested on real hardware in this release
  (installer, voice, face swap, VB-Cable). **Linux and macOS builds are
  produced in CI and smoke-tested only** (imports, bundle/package structure,
  archive checks) and were **not** verified on physical hardware with
  PipeWire/BlackHole, cameras or Colab.
- Colab T4 is a free, shared Google resource: capacity (503), idle stops
  (10–30 min) and policy changes are outside our control; auto-reconnect
  mitigates idle stops but cannot guarantee a T4.
- InsightFace face models are **non-commercial research** models; commercial
  use requires a license from InsightFace.
- Virtual camera requires OBS Studio (Windows/macOS/Linux) or v4l2loopback
  (Linux, best effort); Linux virtual camera support is experimental.
- Builds are not code-signed (macOS ad-hoc signed; Windows SmartScreen warns).
- GPU acceleration for local voice depends on OS/provider: DirectML on
  Windows, CUDA/CoreML if a matching ONNX Runtime build is installed, CPU
  otherwise.

## [Unreleased]

- Nothing yet.

[1.0.0]: https://github.com/AkitaFI/VirtualLive/releases/tag/v1.0.0
[1.1.0]: https://github.com/AkitaFI/VirtualLive/releases/tag/v1.1.0
[1.1.1]: https://github.com/AkitaFI/VirtualLive/releases/tag/v1.1.1
[1.2.0]: https://github.com/AkitaFI/VirtualLive/releases/tag/v1.2.0
[1.3.0]: https://github.com/AkitaFI/VirtualLive/releases/tag/v1.3.0
[1.3.1]: https://github.com/AkitaFI/VirtualLive/releases/tag/v1.3.1
[1.3.2]: https://github.com/AkitaFI/VirtualLive/releases/tag/v1.3.2
