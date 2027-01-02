# VirtualLive — архитектура и контракты (внутренняя спецификация)

Этот файл — краткое описание того, как устроено приложение после объединения
RVC Voice Changer и AI Face Swap в один продукт **VirtualLive**.

## Раскладка репозитория

```
VirtualLive/
├── app.py                 # единая точка входа (VirtualLive)
├── vl/                    # оболочка, вкладка «Установка», загрузки, платформа
│   ├── paths.py           # все пути приложения/данных (env-переопределения)
│   ├── plat.py            # ОС-специфика (виртуальный кабель, desktop, скрытые окна)
│   ├── downloads.py       # менеджер загрузок (прогресс, отмена, докачка, sha256)
│   ├── catalog.py         # каталог голосов и моделей
│   ├── installer.py       # установка драйверов/моделей/голосов без UI (логика)
│   ├── install_tab.py     # вкладка «Установка»
│   ├── updater.py         # проверка/скачивание/установка обновлений (GitHub Releases)
│   ├── smoke_updater.py   # smoke-тест апдейтера и карточек «Обновления»/«Аккаунт»
│   └── shell.py           # окно VirtualLive: сайдбар + три вкладки
├── voice/                 # движок и UI голоса (RVC v2 ONNX + Colab T4 + локально)
│   ├── voice_tab.py       # VoiceTab(ctk.CTkFrame)  — встраиваемая вкладка «Голос»
│   ├── ui_modern.py       # построение UI вкладки (build(app, parent))
│   ├── colab_runtime.py   # Colab: аккаунты, T4, туннель, bootstrap, голоса
│   ├── server_streaming.py, rvc_onnx.py, local_rvc_up.py, ...
│   ├── rvc-client-rs/     # Rust-клиент (микрофон → сервер → виртуальный кабель)
│   └── tools/
│       ├── login_helper.py  # OAuth вход в Google-аккаунт (loopback)
│       ├── account_admin.py # отзыв доступа / удаление аккаунта (Install tab)
│       └── smoke_*.py       # smoke-тесты (oauth_scopes, accounts_admin, linux_audio, …)
├── faceswap/              # движок и UI замены лиц (InsightFace/inswapper + DLC-пайплайн)
│   ├── fs_tab.py          # FaceSwapTab(ctk.CTkFrame) — вкладка «Замена лиц»
│   ├── engine.py, webcam_live.py, fs_service.py, shared_backend.py, ...
│   ├── dlc_bridge.py      # мост к вендоренному DLC: настройка globals, фото/видео/live
│   ├── dlc_look.py        # legacy-режимы маски (feather/multiband/insightface) + общие опции
│   ├── dlc/               # ВЕНДОРЕННЫЙ Deep-Live-Cam 2.2 (AGPL-3.0): modules/..., LICENSE, README.md
│   ├── dlc_bundle.zip     # бандл для Colab (НЕ в git; собирается по требованию)
│   └── requirements*.txt  # зависимости по ОС
├── assets/                # иконки (virtuallive.ico / .png)
├── docs/                  # документация, лицензии
├── packaging/             # Inno Setup (.iss), .deb, .pkg/.dmg, скрипты сборки
├── scripts/               # aux-скрипты (установка вирт. кабеля Linux и т.п.)
├── .github/
│   ├── workflows/         # CI: сборка релизов для Windows/Linux/macOS
│   ├── ISSUE_TEMPLATE/    # bug_report.yml, feature_request.yml, config.yml (EN/RU)
│   └── PULL_REQUEST_TEMPLATE.md
├── cloud-pack/voice/      # базовые модели RVC (contentvec/rmvpe/mel_basis) — НЕ в git,
│                          #   скачиваются вкладкой «Установка» (или кладутся вручную)
├── voice/voices/          # установленные голоса (НЕ в git; в репо только voices.json)
├── voice/accounts/        # профили Google-аккаунтов (НЕ в git; у каждого пользователя свои)
├── faceswap/models/       # модели замены лиц (НЕ в git; скачиваются вкладкой «Установка»)
├── runtime/               # встроенный Python 3.11 + зависимости + rvc-client (НЕ в git)
├── cache/                 # кэш загрузок (НЕ в git)
└── logs/                  # логи (НЕ в git)
```

В установленной сборке та же раскладка: корень приложения — папка, где лежит
`app.py`. Все данные (голоса, аккаунты, модели, логи, settings) пишутся в
пределах корня приложения (пользователь имеет права на запись).

## Архитектура: Rust и Python (что где работает)

VirtualLive — **смешанное Rust + Python приложение**, а не «полностью на Rust»:

* **Rust** — лаунчер Windows `VirtualLive.exe` (`packaging/launcher-rs`:
  крошечный GUI-лаунчер, запускающий `runtime\python\pythonw.exe app.py`,
  логики приложения в нём нет) и RVC-аудиоклиент `rvc-client`
  (`voice/rvc-client-rs`: захват микрофона, лёгкий DSP, HTTP к RVC-серверу,
  вывод в виртуальный кабель). Клиент используется по умолчанию ради низкого
  потребления CPU/RAM на ПК (~10 МБ ОЗУ против ~100 МБ у Python-фолбэка
  `voice/client_rvc.py`); в логе — строка «Rust, ~10 МБ ОЗУ».
* **Python 3.11** (встроенный runtime) — интерфейс, вкладка «Установка» и сами
  движки голоса/замены лиц (ONNX Runtime, InsightFace, вендоренный
  Deep-Live-Cam, менеджер обучения). Тяжёлый ИИ-стек остаётся в Python.

Ресурсы:

* **Colab-режим** — тяжёлый инференс (RVC, замена лиц, обучение) идёт на T4;
  на ПК работают только UI, Rust-клиент и HTTP/SSH-туннель. Фото/видео для
  замены лиц передаются на T4 и обратно по тому же туннелю. Веб-камера всегда
  локальная (через Colab +~1 с на кадр).
* **Локальный режим** — те же ONNX-модели на GPU ПК (DirectML/CUDA/CoreML) или
  CPU. Загрузка моделей голоса ≈5–10 с (≈7 с в dev-логе), замена лиц — ≈10 с
  при первом использовании, затем модели переиспользуются. `--threads`
  (`RVC_THREADS`) ограничивает intra-op потоки ONNX Runtime; на Colab
  выставляется `OMP_NUM_THREADS=8`.
* **Остановка** — «■ Стоп» останавливает голосовой клиент и используемую им
  сессию; после ручной остановки автоперезапуск/автопереподключение не идут.
  Rust-клиент завершается и по Ctrl+C при ручном запуске.

## Пути

Единый источник правды — `vl/paths.py`:

* `vl.paths.ROOT` — корень приложения;
* `VOICES_DIR` = `<root>/voice/voices` (переопределяется `VL_VOICES_DIR`);
* `ACCOUNTS_DIR` = `<root>/voice/accounts` (`VL_ACCOUNTS_DIR`);
* `BASE_MODELS_DIR` = `<root>/cloud-pack/voice` (`VL_MODELS_DIR`);
* `FS_MODELS_DIR` = `<root>/faceswap/models` (`VL_FS_MODELS`);
* `CACHE_DIR` = `<root>/cache`, `RUNTIME_DIR` = `<root>/runtime`;
* `runtime_python()` — интерпретатор встроенного runtime (или `sys.executable` в dev).

Модули движка не обязаны импортировать `vl` (они должны работать и на Colab, и
автономно) — достаточно повторять те же умолчания и читать те же env-переменные.

Важно: в исходном коде `wincolab.py` / `RVC_Launcher.py` использовали
`HERE = voice/`, `WS = родитель = корень`. После переименования `rvc-cloud` →
`voice` это остаётся верным: `WS` по-прежнему корень приложения, поэтому
`WS/cloud-pack`, `WS/faceswap` работают без изменений.

## Вкладки

`vl/shell.py` создаёт окно (CustomTkinter, тёмная тема, 1400×900, минимум
1240×780), слева — сайдбар с логотипом «VirtualLive» и кнопками:

1. **Голос** — `voice.voice_tab.VoiceTab(parent)` (встраиваемая вкладка).
2. **Замена лиц** — `faceswap.fs_tab.FaceSwapTab(parent)`.
3. **Установка** — `vl.install_tab.InstallTab(parent)`.

Вкладки создаются лениво (при первом открытии) и остаются живыми при
переключении. При закрытии окна оболочка вызывает `shutdown()` у созданных
вкладок (остановка голоса/клиента/веб-камеры, сохранение настроек, закрытие
логов) и затем закрывает окно.

Контракт встраиваемых вкладок:

```python
class VoiceTab(ctk.CTkFrame):      # voice/voice_tab.py
    def __init__(self, master): ...  # НЕ вызывает title/geometry/iconbitmap/protocol
    def shutdown(self) -> None: ...  # остановить всё, сохранить настройки, закрыть лог

class FaceSwapTab(ctk.CTkFrame):   # faceswap/fs_tab.py
    def __init__(self, master): ...
    def shutdown(self) -> None: ...
```

`voice_tab.py` / `fs_tab.py` по-прежнему должны работать и как отдельные
приложения (см. `python voice/voice_tab.py` / `python faceswap/fs_tab.py` —
необязательно, но удобно для отладки). Оболочка импортирует их, добавив
`voice/` и `faceswap/` в `sys.path`.

## Кросс-платформенность

Целевые ОС: Windows 10/11 x64, macOS (arm64 + x64), Linux x64.

| Что | Windows | macOS | Linux |
|-----|---------|-------|-------|
| Виртуальный кабель (выход голоса) | VB-Audio Virtual Cable (`CABLE Input`) — официальный установщик с vb-audio.com | BlackHole 2ch (pkg с existential.audio) | PipeWire null-sink `VirtualLive_Cable` |
| Что выбрать в игре/Discord | `CABLE Output (VB-Audio Virtual Cable)` | `BlackHole 2ch` | `VirtualLive_Cable` (Monitor) |
| Вход веб-камеры | DirectShow (`cv2.CAP_DSHOW`, `cv2-enumerate-cameras`) | AVFoundation (`cv2.CAP_AVFOUNDATION`), перечисление через OpenCV | V4L2 (`cv2.CAP_V4L2`) |
| Виртуальная веб-камера (Face Swap live) | OBS Virtual Camera (pyvirtualcam backend="obs") | OBS Virtual Camera (если доступен) | OBS Virtual Camera / v4l2loopback (best-effort) |
| Локальный GPU для ONNX | DirectML (`onnxruntime-directml`) → CPU | CoreML (если доступен) → CPU | CUDA (если `onnxruntime-gpu` + CUDA) → CPU |
| Colab CLI | встроенный runtime: `runtime/Scripts/colab.exe` | `runtime/bin/colab` | `runtime/bin/colab` |
| SSH | `ssh.exe` (OpenSSH, Windows 10+) | `/usr/bin/ssh` | `/usr/bin/ssh` |
| Туннель Colab | `ssh -F <cfg> -N -L ... -R ...` через `colab ssh --proxy-mode` | то же | то же |
| OAuth вход | `login_helper.py` (loopback) | то же | то же |
| Установка | Inno Setup `.exe` | `.pkg`/`.dmg` | `.deb` + `.tar.gz` |

Внимание: RVC-клиент (`rvc-client-rs`) — отдельный Rust-бинарник (cpal).
В установленной сборке он лежит в `runtime/bin/rvc-client[.exe]`; при
отсутствии используется Python-клиент `voice/client_rvc.py`. Имя устройства
вывода (виртуального кабеля) передаётся клиенту явно через `RVC_OUT_DEV`,
поэтому дефолт в Rust-клиенте — только запасной.

### Colab-аккаунты

* У каждого пользователя СВОИ аккаунты; в репозитории/сборке нет токенов,
  email-ов, `winaccounts/` и т.п. Каталог аккаунтов — `VL_ACCOUNTS_DIR`
  (`<root>/voice/accounts`, в старом коде `winaccounts`).
* Один аккаунт = отдельный профиль со своим `HOME`/`USERPROFILE`/`APPDATA`/
  `XDG_*`, чтобы `colab-cli` хранил токен и сессии раздельно.
* Токен хранится в plaintext-keyring внутри профиля аккаунта
  (`PYTHON_KEYRING_BACKEND=keyrings.alt.file.PlaintextKeyring`). Проверка
  наличия токена должна искать `keyring_pass.cfg` рекурсивно внутри профиля
  (путь зависит от ОС).
* `account_env(n)`:
  * Windows: `USERPROFILE`, `HOME`, `APPDATA`, `LOCALAPPDATA` → профиль;
  * macOS/Linux: `HOME`, `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `XDG_CACHE_HOME` →
    профиль; `USERPROFILE`/`APPDATA` тоже можно выставить (безвредно).
  * всем: `PYTHON_KEYRING_BACKEND=keyrings.alt.file.PlaintextKeyring`,
    `PYTHONIOENCODING=utf-8`.
* `find_colab()`: в dev-чекауте, если есть `voice/pycolab/Scripts/colab.exe`,
  используется он; иначе — `colab`/`colab.exe` рядом с `sys.executable`
  (встроенный runtime) или `shutil.which("colab")`.
* `login_helper.py` должен находить `colab_cli` через import (а не только по
  пути `voice/pycolab`), т.к. в установленной сборке пакет стоит в runtime.
* SSH-ключ: если `~/.ssh/id_ed25519` отсутствует — создать
  (`ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519`). SSH-конфиг туннеля:
  `UserKnownHostsFile` = `NUL` на Windows, `/dev/null` на POSIX.
* В `_win_ssh_config` (переименовать в `_ssh_config`) команда ProxyCommand
  должна корректно работать на POSIX (кавычки вокруг путей) и на Windows.

### Голоса и модели

* **Голоса пользователя не публикуются.** В репо — только пустой
  `voice/voices/voices.json` (default "", voices []). Вкладка «Установка →
  Голоса» умеет: скачать голос из каталога (демо-голос из релиза), импортировать
  `.zip`/папку (standard/RVC export), скачать по прямой ссылке, а также
  отправить в «Голос → Создать голос (обучить)».
* `voice/colab_runtime.py` и `colab_bootstrap.py` не должны быть завязаны на
  конкретный id `rvc_voice`: голос по умолчанию берётся из реестра
  (`voices.json`), в бутстрап передаётся `RVC_BOOT_VOICE` (id из реестра).
* Пакет для Colab (`RVC-Voice-Cloud-Pack.zip`): в установленной сборке
  формируется динамически из `cloud-pack/voice` (базовые модели) + выбранного
  голоса, либо (проще и надёжнее) уходит на рантайм по частям/файлам через
  туннель 19000. Нужно убрать жёсткий `PACK_SIZE`/`tmpfiles`-зеркала и
  захардкоженный `rvc_voice`: рантайм должен получать:
  * базовые модели: `contentvec.onnx`, `rmvpe.onnx`, `mel_basis.npy` из
    `BASE_MODELS_DIR` (проверять наличие; если нет — понятная ошибка
    «скачайте базовые модели во вкладке Установка»);
  * выбранный голос: файлы `voice.onnx`, `index.npy`, `rvc.json` (и
    `meta.json`/`reference.wav`, если есть) — через существующий механизм
    `switch_voice` (PC 19000 → `/content/voices/<id>/`).
  * Простейший совместимый путь: на рантайме скачивать файлы напрямую с
    19000 (`/cloud-pack/voice/<file>`, `/voice/voices/<id>/<file>`) — reverse
    SSH forward уже есть. `colab_bootstrap.py` умеет: если базовых моделей нет
    в `/content/cloud-pack/voice` — скачать с `http://127.0.0.1:19000/...`.
    Пакет-зип можно оставить как fallback, если он есть локально, но не
    требовать его.
* Модели замены лиц: `faceswap/models/` — `inswapper_128.onnx` (HF
  hacksider/deep-live-cam), `gfpgan-1024.onnx` (HF), `buffalo_l.zip`
  (GitHub insightface model-zoo) — скачиваются вкладкой «Установка».
  `fs_bootstrap.py` уже умеет тянуть их с PC 19000; в установленной сборке они
  лежат в `faceswap/models` и доступны по 19000. **Порт 19000 — ограниченный
  read-only файловый сервер `voice/pc_file_server.py`**: он отдаёт только
  allowlist (скрипты рантайма, `voices.json`, файлы голосов, базовые модели,
  DLC-бандл, данные обучения, модели замены лиц, опциональный legacy-пак) и
  отвечает 404 на `voice/accounts/**`, `voice/winaccounts/**`, логи, кэш,
  произвольные файлы и обходы путей (см. `SECURITY.md`).
* Базовые модели RVC (`contentvec.onnx`, `rmvpe.onnx`, `mel_basis.npy`) — в
  релизе как `vl-base-models.zip`.

### DLC (Deep-Live-Cam) в `faceswap/dlc/`

С версии, впервые включающей этот код, замена лиц идёт через **настоящий
пайплайн Deep-Live-Cam 2.2** (upstream `hacksider/Deep-Live-Cam`, коммит
`70f36094eed3e32117eefe770290be22a226e3c6`, AGPL-3.0), вендоренный в
`faceswap/dlc/` и доработанный для VirtualLive. Сам VirtualLive (весь
combined work) с этого момента распространяется под **AGPL-3.0**; см.
корневой `LICENSE`, `NOTICE.md`, `THIRD_PARTY.md` и `faceswap/dlc/README.md`.

**Раскладка.**

```
faceswap/dlc/
├── LICENSE                 # AGPL-3.0 upstream (байт-в-байт)
├── README.md               # атрибуция, список изменений VirtualLive
├── __init__.py
└── modules/                # upstream modules/* (без UI/CLI/metadata/tests)
    ├── face_analyser.py, face_swapper.py*, face_enhancer.py*, face_masking.py*,
    │   live_face_tracker.py, model_downloader.py, utilities.py,
    │   gpu_processing.py, onnx_optimize.py, platform_info.py,
    │   cluster_analysis.py, globals.py, paths.py, core.py (шим), typing.py
    └── processors/frame/   # core.py, face_swapper.py, face_enhancer.py,
                            # face_masking.py, _face_blend.py, _onnx_enhancer.py
```

\* `face_swapper`/`face_enhancer`/`face_masking` фактически лежат в
`modules/processors/frame/`. Не вендорятся: PySide6-UI (`ui.py`, `ui.json`),
upstream `core.py` (CLI/GUI), `run.py`, `metadata.py`, `capturer.py`,
`video_capture.py`, `predicter.py`, `tests/`, локали/медиа/модели.

**Ключевые изменения VirtualLive** (полный список — `faceswap/dlc/README.md`):
- `modules.*` → `dlc.modules.*`; `faceswap/` должен быть в `sys.path`
  (это делает `dlc_bridge.py`).
- `dlc/modules/paths.py`: `MODELS_DIR` = `<faceswap>/models`
  (`VL_FS_MODELS`/`FS_MODELS`), `set_models_dir()`; `ffmpeg_exe()` =
  `imageio-ffmpeg` (затем `PATH`); `ffprobe_exe()` — только системный или
  `None`; `set_temp_root()` — временные файлы DLC не рядом с видео
  пользователя. `utilities.py` и `processors/frame/core.py` используют
  `ffmpeg_exe()`; `detect_fps`, `get_video_duration`,
  `get_video_dimensions`, `estimate_frame_count` при отсутствии `ffprobe`
  падают обратно на OpenCV (`cv2.VideoCapture`).
- `dlc/modules/core.py` — минимальный шим: `update_status(message, scope)` +
  `set_listener(callback)` (вызывается из `dlc_bridge.configure(log=...)`);
  upstream CLI/UI не вендорится.
- `cluster_analysis.py`: `sklearn.cluster.KMeans` импортируется опционально
  (sklearn в runtime нет; нужен только для multi-face mapping, который
  VirtualLive не показывает).
- `face_analyser.py`: `buffalo_l` читается из `<faceswap>/models/buffalo_l`
  (плоская раскладка; fallback `<models>/insightface/models/buffalo_l`), без
  скачивания в `~/.insightface`; при 0 лиц на пороге 0.5 — повтор на
  `fallback_det_thresh` (0.2).
- `globals.py`: добавлены `mask_blur_kernel`, `face_mask_blur`,
  `eyes_mask_size`, `eyebrows_mask_size`, `det_thresh`, `fallback_det_thresh`.
- `processors/frame/core.py`: у `process_video_in_memory` появились
  `source_face`, `target_picker`, `progress_cb`, `cancel_event`,
  `pipeline_detect` (на DirectML детектор не запускается в отдельном потоке).
- GPEN-BFR, NSFW-фильтр и `map_faces` **не используются** (мёртвые ветки
  upstream остались; `dlc_bridge.configure()` принудительно выставляет
  `map_faces = False`, `nsfw_filter = False`); используются только inswapper +
  GFPGAN-1024.

**`faceswap/dlc_bridge.py` — точка интеграции.** Модуль импортирует
`dlc.modules.*` лениво (только при `mask_mode == "dlc"`), добавляет
`faceswap/` в `sys.path` и является **единственным** местом, которое пишет в
`dlc.modules.globals`:
- `configure(providers=..., models_dir=..., det_size=..., temp_root=..., log=...)`
  — провайдеры ONNX Runtime (из `engine.pick_providers()`), `set_models_dir`,
  `face_swapper.models_dir` / `face_enhancer.models_dir`, сброс кэшей при
  смене модели/провайдеров/`det_size`, `map_faces=False`, `nsfw_filter=False`,
  `keep_fps/keep_audio`, `video_encoder="libx264"`, `video_quality=20`,
  `log_level="error"`, `headless=True`; возвращает эффективный список
  провайдеров.
- `apply_options(look, which)` — маппинг `LookOptions` из UI: `mask_mode`,
  `forehead_height`, `mouth_mask`, `mouth_mask_size`, `poisson_blend`,
  `opacity`, `sharpness`, `interpolation`, `interpolation_weight`, `enhancer`;
  `which="largest"|"all"` → `globals.many_faces`.
- `is_dlc_look(look)` — `True` для `mask_mode == "dlc"` (или `None`); иначе
  запрос уходит в legacy `dlc_look.py`.
- `source_faces` / `target_faces` / `prepare_for_source` / `ensure_landmarks` —
  детекция через DLC `face_analyser`, сортировка **по размеру лица**
  (`_sort_largest`), выбор крупнейшего (или всех), привязка `landmark_2d_106`
  при необходимости.
- `swap_photo(src, dst, out, which, det_size, face_index, look, enhancer,
  providers, models_dir, progress_cb, log)` → число заменённых лиц: DLC
  `swap_face` + `face_enhancer.enhance_face` (GFPGAN), запись
  `imwrite_unicode`.
- `swap_video(src, target, out, ..., cancel_event, temp_root, ...)` →
  `(ok, frames)`: DLC `process_video_in_memory` (FFmpeg-пайпы decode →
  swap → encode в памяти), затем `finalize_output` (аудио/тайминг); отмена
  через `cancel_event` → `dlc_bridge.Cancelled`.
- Live: `create_async_swapper()` (`face_swapper.AsyncLiveSwapper`),
  `live_swap`, `async_live_swap`, `paste_result`, `post_process`
  (резкость + временная интерполяция), `enhance_live`,
  `reset_live_state()` (сброс `PREVIOUS_FRAME_RESULT`).
- `engine.py`, `webcam_live.py` и `fs_service.py` сохраняют свой публичный API
  (`LookOptions`, `SwapResult`, `FaceSwapEngine`) и при `is_dlc_look(look)`
  вызывают bridge; при legacy-режимах — прежний код `dlc_look.py` /
  `blending.py`.

**Legacy fallback (`faceswap/dlc_look.py`).** Собственная реализация
VirtualLive (не код DLC) остаётся для режимов маски **кроме `"dlc"`**:
`feather` («Мягкая (наша)»), `multiband` («Мультибэнд (наша)»),
`insightface` (классическая вклейка insightface; в меню UI не выведена, но
принимается API и smoke-тестами). В UI это пункты меню маски
(`fs_tab.py::_mask_mode`); по умолчанию — «DLC (мягкий овал)» → `dlc` →
bridge. `dlc_look.py` также хранит общие `LookOptions` / `to_look_options`
для UI и сервиса и используется fs_service/engine/webcam как запасной путь,
если DLC-пайплайн недоступен.

**Модели.** Всегда `faceswap/models` (переопределение `VL_FS_MODELS` /
`FS_MODELS`): `inswapper_128.onnx` (или `inswapper_128_fp16.onnx`),
`buffalo_l/` (плоско: `det_10g.onnx`, `w600k_r50.onnx`, `2d106det.onnx`, ...),
опционально `gfpgan-1024.onnx`. В репозиторий/сборку **не входят**; ставятся
вкладкой «Установка» (`vl/catalog.py` → HuggingFace `hacksider/deep-live-cam`
для inswapper/gfpgan, GitHub InsightFace model-zoo для `buffalo_l.zip`),
скачиваются с ПК в Colab через `fs_bootstrap.py --pull-models`. DLC
`model_downloader.ensure_model()` — только запасной путь, если файла нет
локально (HuggingFace, TLS через certifi); `ensure_insightface_pack()` кладёт
`buffalo_l` в `<models>/buffalo_l`, а не в `~/.insightface`.

**Colab-бандл.** `voice/colab_runtime.py::ensure_fs_bundle()` (по требованию)
собирает `faceswap/dlc_bundle.zip` (gitignored, кэшируется) из
`faceswap/dlc_bridge.py`, `faceswap/dlc/__init__.py`, `faceswap/dlc/LICENSE`,
`faceswap/dlc/README.md` и всех `faceswap/dlc/modules/**/*.py` (без
`__pycache__`/`.pyc`, моделей и личных данных) и добавляет его в
`FS_RUNTIME_ITEMS` для отправки на рантайм пользователя. Остальные файлы
сервиса (`fs_service.py`, `dlc_look.py`, `blending.py`, `fs_bootstrap.py`)
пушатся отдельными элементами. На рантайме `voice/fs_bootstrap.py::
ensure_dlc_bundle()` скачивает `faceswap/dlc_bundle.zip` с ПК (19000),
проверяет, что в архиве только `dlc_bridge.py` и `dlc/**` (zip-slip guard), и
атомарно распаковывает в `/content/faceswap/` (итог:
`/content/faceswap/dlc_bridge.py` + `/content/faceswap/dlc/modules/...`, со
стампом `.dlc_bundle.stamp` и очисткой старых `__pycache__`); если бандл
недоступен — печатает `FS_DLC_BUNDLE_MISSING` и сервис продолжает работать в
legacy-режиме `dlc_look`. Затем `fs_bootstrap.py` поднимает `fs_service.py
:8766` с `--root /content/faceswap --models /content/faceswap/models`. Модели
в бандл не входят — их по-прежнему тянет `fs_bootstrap.py --pull-models` с ПК
(19000) или они уже лежат на рантайме. `dlc_bundle.zip` в git не хранится
(`.gitignore`, `*.zip`); в установленную сборку не кладётся и создаётся на
месте.

**Лицензирование и обязанности контрибьюторов (AGPL-3.0).**
- Совокупная работа (VirtualLive + `faceswap/dlc/`) распространяется под
  **AGPL-3.0**: корневой `LICENSE` — полный текст AGPL-3.0 (идентичен
  `faceswap/dlc/LICENSE`), `NOTICE.md` — происхождение и переход GPL-3.0 →
  AGPL-3.0 (старые релизы ≤ v1.1.1 остаются под GPL-3.0), `THIRD_PARTY.md` —
  третьи стороны и модели. Репозиторий публичный, исходники доступны; при
  распространении сборок/изменённых версий нужно предоставлять исходный код
  (в т.ч. §13 AGPL для сетевых версий).
- `faceswap/dlc/` — **вендоренный upstream**: не переписывать без причины,
  сохранять `faceswap/dlc/LICENSE` и уведомления об авторстве, фиксировать
  upstream-коммит и все локальные изменения в `faceswap/dlc/README.md`
  (AGPL §5 — помечать изменённые файлы, комментарии "Local modification
  (VirtualLive)").
- **Не добавлять** код/ассеты, несовместимые с AGPL-3.0 (проприетарный,
  non-commercial-only, GPL-2.0-only без проверки совместимости и т.п.);
  новые сторонние компоненты/модели — в `THIRD_PARTY.md` с происхождением и
  лицензией. Не копировать в свои файлы код из DLC/других AGPL-проектов;
  независимые реализации (как legacy `dlc_look.py`) — можно, если написаны с
  нуля.
- **Модели не входят** в репозиторий и не покрыты AGPL-3.0: `inswapper_128`,
  `buffalo_l`, `gfpgan-1024` — некоммерческие исследовательские модели
  InsightFace; не коммитить их, не класть в бандл/сборку.
- Обновление upstream: скопировать изменённые `modules/*`, заново применить
  патчи из `faceswap/dlc/README.md`, обновить коммит в README/THIRD_PARTY/
  CHANGELOG, прогнать smoke-тесты `faceswap/tools/`. Security-фиксы upstream
  могут требовать ручного бэкпорта (см. `SECURITY.md`).

### Вкладка «Установка» (`vl/install_tab.py` + `vl/installer.py`)

Нужна для: драйверов, моделей, голосов, Colab-аккаунтов, диагностики.
Секции (карточки, тёмная тема в стиле оболочки):

1. **Проверка окружения** — строки статуса: виртуальный кабель, базовые модели
   голоса, модели замены лиц, голоса (N), Colab-аккаунты (N), SSH-ключ,
   Colab CLI, встроенный runtime. Кнопка «Обновить».
2. **Драйверы**:
   * Windows: VB-Cable. Кнопка «Установить VB-Cable». Логика: если драйвер уже
     установлен (проверить `C:\Program Files\VB\CABLE\VBCABLE_Setup_x64.exe`
     или устройство `CABLE Input` через sounddevice) — писать «установлен».
     Иначе: скачать официальный `https://download.vb-audio.com/Download_CABLE/VBCABLE_Driver_Pack45.zip`
     (1.3 МБ) в `cache/vbcable`, распаковать в `cache/vbcable`, запустить
     `VBCABLE_Setup_x64.exe` с повышением прав (UAC), дождаться завершения,
     затем спросить «Перезагрузить компьютер сейчас?» (messagebox Да/Нет →
     `shutdown /r /t 5`). Законно: НЕ встраивать VB-Cable в установщик, а
     скачивать с сайта автора; в UI указать «VB-Cable — donationware,
     vb-audio.com».
   * macOS: BlackHole 2ch. Скачать `https://existential.audio/downloads/BlackHole2ch-0.7.1.pkg`,
     установить через `osascript -e 'do shell script "installer -pkg ... -target /" with administrator privileges'`.
     Перезагрузка не нужна; подсказать перезапуск звука/приложения.
   * Linux: PipeWire/PulseAudio null-sink `VirtualLive_Cable`. Создать
     `~/.config/pipewire/pipewire.conf.d/50-virtuallive.conf` (context.objects
     adapter/null-audio-sink, node.name=VirtualLive_Cable, media.class=Audio/Sink)
     + запасной вариант через `pactl load-module module-null-sink` и
     `~/.config/autostart/virtuallive-cable.desktop` (или `pulse/default.pa`).
     Перезапустить `pipewire`/`wireplumber`/`pipewire-pulse` (user services)
     или `pulseaudio -k`. Права root не нужны. Показать подсказку выбрать
     «VirtualLive_Cable» в приложении.
3. **Модели**:
   * «Базовые модели голоса» (≈280 МБ): `vl-base-models.zip` из релиза →
     распаковать в `cloud-pack/voice` (`contentvec.onnx`, `rmvpe.onnx`,
     `mel_basis.npy`). Проверка размеров.
   * «Модели замены лиц» (≈1.2 ГБ): inswapper (HF), gfpgan (HF, опционально —
     можно ставить галочку «улучшать лицо»), buffalo_l (GitHub zip →
     распаковать в `faceswap/models/buffalo_l`). Прогресс по каждому файлу.
   * Кнопка «Скачать всё нужное».
4. **Голоса**: список установленных (имя, регистр, эпохи); каталог
   (`vl.catalog.VOICE_CATALOG`, демо-голос из релиза) с кнопкой «Скачать»;
   «Добавить голос из файла…» (zip / папка — через `voices.import_voice`);
   «Добавить по ссылке…» (URL → zip → import); удалить голос (с
   подтверждением). После установки — обновить список в `VoiceTab`
   (`refresh_voices`) и InstallTab.
5. **Colab-аккаунты**: список (email, статус токена), кнопка «Войти через
   Google…» — можно переиспользовать логику `VoiceTab.add_account` или
   реализовать в `installer.py` запуск `login_helper.py` + открытие браузера;
   после успеха обновить оба списка. Пояснение: «Нужен хотя бы один
   Google-аккаунт с доступом к Colab; аккаунты не входят в сборку, вы
   входите сами». Ссылка на страницу входа.
   * **Google permissions (Colab only)** — read-only проверка сохранённых
     scope'ов (`oauth_inspect`) + «Reconnect Google (Colab only)»
     (`login_helper --revoke-old`).
   * **Manage Google account** — селектор аккаунта, «Revoke Google access»
     (`account_admin.revoke_access`: отзыв гранта + очистка локального токена,
     профиль остаётся с маркером «ожидает входа») и «Remove account»
     (`account_admin.remove_account(revoke=True)`: подтверждение → best-effort
     стоп сессии → отзыв гранта → удаление `voice/accounts/accountN` →
     переключение active на следующий аккаунт с токеном). Голоса/модели/
     настройки не трогаются.
6. **Обновления** (карточка между «Аккаунтами» и «О программе»):
   переключатель «Проверять обновления автоматически (раз в сутки)»,
   «Проверить обновления», строка текущей версии, состояние
   (последняя/доступна vX.Y.Z/не удалось), краткие заметки релиза и кнопка
   «Скачать и установить {версия}» + «Страница релиза». См. раздел
   «Обновления (`vl/updater.py`)».
7. **О программе**: версия, ссылка на GitHub, лицензия, папки (открыть);
   строка-дисклеймер («открытый код / нет сбора данных / ответственность
   пользователя», AGPL-3.0 §15–16) и кнопки-ссылки: «Сообщить об ошибке /
   предложить идею» (`paths.ISSUES_URL` → GitHub Issues с шаблонами),
   «Безопасность (приватный отчёт)» (`paths.SECURITY_URL` → SECURITY.md),
   «Приватность и данные» (`paths.PRIVACY_URL`), «Лицензия и уведомления»
   (`paths.NOTICE_URL`). Тексты — ключи `install.about_disclaimer` и
   `install.report_*` в `vl/i18n.py` (EN+RU), обновляются `retranslate()`.

Все долгие действия — в отдельных потоках, UI не блокируется; прогресс и
логи в виджетах; отмена загрузок; ошибки показывать текстом (messagebox).

### Обновления (`vl/updater.py`)

Публичный контракт (используется `vl/install_tab.py` и `vl/shell.py`):

```python
current_version() -> str
parse_version(v) / is_newer(a, b) -> bool
auto_check_enabled() / set_auto_check(bool)       # умолчание ON
auto_download_enabled() / set_auto_download(bool)  # умолчание OFF
should_auto_check() -> bool                       # с учётом 24-часового кэша и backoff
check_for_update(force=False, timeout=8.0, _fetch=None) -> dict
auto_check_startup(force=False) -> dict
cached_update() -> dict
installer_asset(info) -> dict | None              # выбор ассета под ОС
download_update(info, progress=None, cancel=None, log=None,
                timeout=180, retries=3) -> dict    # докачка, размер, SHA-256
apply_update(path) -> dict                        # Windows: запуск /SILENT; иначе ошибка
release_page(info=None) -> str
```

* Источник — GitHub Releases API (`https://api.github.com/repos/AkitaFI/VirtualLive/releases/latest`);
  переопределяется `VL_UPDATE_API` (тесты/зеркало). Никаких данных
  пользователя не отправляется; User-Agent общий.
* Кэш — `cache/ui_settings.json`, ключ `update_cache`: успешный ответ 24 ч,
  ошибка — 1 ч (retry-after). Настройки — `auto_check_updates` (умолчание
  `True`), `auto_download_updates` (умолчание `False`). Приоритет:
  `VL_AUTO_UPDATE=0` → выбор в UI → `cache/update_prefs.json`, записанный
  установщиком (задача `autoupdate`, по умолчанию включена) → ON.
* `download_update`: файл в `cache/updates/<имя>`; докачка `.part`; проверка
  размера и `SHA256SUMS.txt` релиза (если есть). При несовпадении SHA файл
  удаляется, возвращается `{ok: False, error: ...}`. Повторный вызов
  переиспользует уже скачанный проверенный файл.
* `apply_update` (Windows): запускает установщик с
  `/SILENT /SUPPRESSMSGBOXES /NORESTART /TASKS=desktopicon,startmenuicon[,autoupdate]`
  (задача `autoupdate` — по текущей настройке) и возвращает управление; UI
  закрывает окно, чтобы установщик мог заменить файлы. Установщик сохраняет
  `voice/voices/voices.json`, аккаунты, модели, настройки и при тихой
  установке — существующий `cache/update_prefs.json`. На Linux/macOS
  `apply_update` не запускает установку: файл остаётся в `cache/updates/`,
  UI показывает путь и ссылку на релиз.
* Триггер автопроверки: `InstallTab` при создании (`after(700,
  _maybe_auto_check_updates)`); `vl/shell.py` также вызывает
  `auto_check_startup()` в фоне при старте (если включено и не истёк кэш) и
  показывает уведомление в сайдбаре/статусе. Ручная проверка — кнопкой или
  кликом по версии в сайдбаре. После установки/запуска — только уведомление,
  без автоматической установки.
* `vl/smoke_updater.py` — headless-тест: сравнение версий, кэш, ошибки,
  переключатель/приоритеты, скачивание с локального HTTP-сервера + SHA,
  отклонение подмены, UI-карточки EN/RU, состояние «нет аккаунтов».

### Управление аккаунтами (`voice/tools/account_admin.py`)

```python
account_summary(n, *, accounts_root=None, wc=None, oauth_inspect=None) -> dict
revoke_access(n, *, accounts_root=None, revoke_fn=None, clear_token=True) -> dict
remove_account(n, *, revoke=True, accounts_root=None, revoke_fn=None,
               stop_session_fn=None) -> dict
```

* `revoke_access`: POST `https://oauth2.googleapis.com/revoke` (переопределяется
  `VL_OAUTH_REVOKE_URL` для тестов); `HTTP 400 invalid_token` считается
  успехом. При успехе очищает локальный токен (опция `oauth_5ftoken` в
  `keyring_pass.cfg`, legacy `token.json`, `pending_oauth/`) и пишет
  `.oauth_reconnect_pending.json`. При сетевой ошибке токен **не** удаляется
  (`ok=False`).
* `remove_account`: проверка пути (`realpath` внутри корня аккаунтов,
  `accountN`, 1..9999) → best-effort стоп сессии (ограничено 15 с) →
  best-effort отзыв → `shutil.rmtree` → active на наименьший оставшийся
  аккаунт с токеном (иначе 0/файл `active` удаляется). Возвращает
  `revoke_ok`/`revoke_error`; удаление выполняется даже при недоступном Google.
* CLI: `python voice/tools/account_admin.py list|revoke N|remove N
  [--no-clear|--keep-token]`. `VL_ACCOUNTS_DIR` перенаправляет корень (тесты
  не трогают реальные профили). `voice/tools/smoke_accounts_admin.py` —
  регрессионный smoke (keyring/legacy/pending, mocked revoke, remove, active
  fallback, traversal).

### Загрузки (`vl/downloads.py`)

```python
class DownloadError(Exception): ...
def download(url, dest, *, expected_size=None, expected_sha256=None,
             progress=None, cancel=None, timeout=60, retries=3) -> str
```
* докачка `.part` (Range), проверка размера (и sha256, если задан),
  атомарная замена, прогресс `progress(done, total)` (total может быть None),
  отмена через `threading.Event` → `DownloadError("отменено")`.
* `sha256_file(path)`, `human_size(n)`.
* Загрузка zip и безопасная распаковка (`safe_extract_zip`) с защитой от
  path traversal.

### Каталог (`vl/catalog.py`)

* `VOICE_CATALOG`: список словарей `{id, name, description, url, size, sha256,
  filename}` — демо-голос из релиза (`.../releases/download/v1.3.2/voice-demo.zip`).
* `BASE_MODELS_URL` / `BASE_MODELS_ZIP` (`.../vl-base-models.zip`), ожидаемые
  имена файлов.
* `FS_MODEL_URLS`: словарь `{filename: (url, size)}` для inswapper/gfpgan/buffalo.
* Может подтягивать `voices_catalog.json` из репозитория (raw.githubusercontent)
  с таймаутом и fallback на встроенный список — необязательно.

### Сборка (packaging/)

* `packaging/windows/VirtualLive.iss` — Inno Setup 6 (ISCC есть локально:
  `<LOCALAPPDATA>\Programs\Antigravity IDE\resources\app\node_modules\innosetup\bin\ISCC.exe`;
  Russian.isl там же). Ставит `dist\win\VirtualLive\*` в
  `{localappdata}\Programs\VirtualLive`. Задачи: desktop icon (по умолчанию
  вкл), start menu, «Установить драйвер виртуального кабеля VB-Cable» (по
  умолчанию вкл; запускает официальный установщик, скачанный заранее или
  скачиваемый из `[Code]`), после — вопрос о перезагрузке; «Проверять
  обновления автоматически» (`autoupdate`, по умолчанию вкл; в
  `CurStepChanged(ssPostInstall)` пишет `{app}\cache\update_prefs.json`, при
  тихом обновлении существующий файл сохраняется). `[Run]` — запуск
  `app.py` через `VirtualLive.exe` (лаунчер) после установки.
  **Обновление поверх установленной версии** сохраняет пользовательские
  данные: рекурсивный `[Files]` исключает `voice\voices\voices.json`, а сам
  реестр голосов кладётся отдельной строкой `onlyifdoesntexist
  uninsneveruninstall`; `voice/accounts`, `voice/voices/<id>`,
  `faceswap/models`, `voice/settings.json`, `cache/` в `dist` не входят и не
  удаляются.
  `packaging/windows/build.ps1` пишет staged `voices.json` без BOM
  (`UTF8Encoding($false)`), `voice/voices.py::load_registry` читает
  `utf-8-sig`.
* `dist/win/VirtualLive/` (стадия): `app.py`, `vl/`, `voice/`, `faceswap/`,
  `assets/`, `runtime/python/...` (PBS 3.11 + pip deps + `runtime/bin/rvc-client.exe`).
  В `dist` НЕ кладём `cloud-pack/`, `faceswap/models/`, голоса, аккаунты.
* Launcher для Windows: `VirtualLive.exe` — небольшой exe, запускающий
  `runtime\python\pythonw.exe app.py` (можно скомпилировать крошечный C#/Rust
  или использовать `pythonw.exe` + ярлык; но `VirtualLive.exe` удобнее для
  ярлыка и ассоциаций). Простейший вариант — короткий Rust-лаунчер
  (`packaging/launcher-rs`) или C# csc (есть в Windows .NET Framework
  `csc.exe`). Можно обойтись ярлыком на `pythonw.exe app.py` — но отдельный
  exe красив. Решение за packager.
* `packaging/linux/build.sh` — собирает `tar.gz` и `.deb` (fpm нет; можно
  `dpkg-deb --build` на ubuntu-раннере). Содержимое: `app/` + `runtime/` +
  `.desktop`, установка в `/opt/virtuallive` (root) или `~/.local/share`? Для
  `.deb` — `/opt/virtuallive` с запуском от пользователя; runtime в
  `/opt/virtuallive/runtime`; данные пользователя? Наш layout пишет в корень
  приложения — `/opt` не writable. Нужно: в `.deb` приложение в `/opt`, а
  данные — в `~/.local/share/VirtualLive`... Но контракт «корень приложения =
  папка с app.py» и данные внутри. Решение: запуск через
  `/usr/bin/virtuallive` (шелл-скрипт), который при первом запуске копирует
  (или символьно связывает) приложение в `~/.local/share/VirtualLive` и
  запускает оттуда; либо `.deb` вообще ставит всё в `~/.local`? dpkg не может
  в home. Компромисс: `.deb` ставит в `/opt/virtuallive`, а в `/usr/bin/virtuallive`
  скрипт: если `~/.local/share/VirtualLive/app.py` отсутствует — `cp -a
  /opt/virtuallive/. ~/.local/share/VirtualLive/` (первый запуск, ~1.5 ГБ
  копирование), затем `exec ~/.local/share/VirtualLive/runtime/python/bin/python3
  ~/.local/share/VirtualLive/app.py`. Проще и честнее: основной Linux-артефакт —
  `VirtualLive-linux-x64.tar.gz` с `install.sh`, который распаковывает в
  `~/.local/share/VirtualLive`, создаёт `.desktop` на Рабочем столе и в меню,
  и (опционально) настраивает PipeWire. `.deb` — бонус: ставит `/opt` + скрипт
  копирования. OK.
* `packaging/macos/build.sh` — собирает `.app`-бандл? Без py2app можно:
  `VirtualLive.app/Contents/MacOS/VirtualLive` (шелл-скрипт, запускающий
  `runtime/python/bin/python3 app.py`), `Info.plist`, `Resources/` (иконка).
  App root = папка `Contents/Resources/app`? Но данные должны быть writable:
  приложение в `~/Applications/VirtualLive.app` — тогда запись в Resources
  возможна. `.dmg` с приложением + `Установить.command` (кладёт app в
  `~/Applications` и создаёт алиас на Рабочем столе). `.pkg` — по желанию,
  ставит в `/Applications` (тогда данные в `~/Library/Application
  Support/VirtualLive` — но контракт...). Чтобы не усложнять: macOS артефакт —
  `.dmg` (перетащить в Applications) с приложением, которое при первом
  запуске создаёт ярлык на Рабочем столе (это делает shell), а драйвер
  BlackHole ставится из вкладки «Установка» (скачивание + installer с
  админ-паролем). Плюс `install.sh`/`Установить.command` в dmg. Приложение
  кладётся в `~/Applications` (writable) — установщик-скрипт копирует туда.
  `.pkg` можно собрать, ставящий в `/Applications`, но тогда данные в
  `~/Library/Application Support/VirtualLive` — для этого `vl/paths.py` уже
  позволяет переопределить `VL_ROOT`; но проще ограничиться dmg + zip.
  Требование пользователя: «версии для мак» — dmg достаточно; драйвер
  ставится вкладкой. Для Windows — exe-установщик, как просил.
* CI: `.github/workflows/release.yml` — по тегу `v*` (или workflow_dispatch)
  собирает на windows-latest, ubuntu-22.04/24.04, macos-14 (arm64) и, если
  доступен, macos-15-intel (x64); загружает артефакты в Release. Сборка
  runtime: скачать PBS 3.11.18 (20261215) `install_only`, распаковать, `pip
  install -r packaging/requirements/base.txt` (+ os-specific), скачать
  rvc-client из... Rust собирать на раннере (`cargo build --release` в
  `voice/rvc-client-rs`) и положить в `runtime/bin`. Затем `packaging/build_*`.
  Windows-раннер может собрать Inno (choco install innosetup / или ISCC уже
  есть? GitHub windows-latest имеет Inno Setup? Обычно нет; `choco install
  innosetup -y`). Локально Inno 6 из Antigravity — для теста.
* Релиз `v1.3.2` ассеты: `VirtualLive-Setup-1.3.2.exe`,
  `VirtualLive-1.3.2-linux-x64.tar.gz`, `VirtualLive-1.3.2-linux-amd64.deb`,
  `VirtualLive-1.3.2-macos-arm64.dmg`, `VirtualLive-1.3.2-macos-x64.dmg` (если
  соберётся), `vl-base-models.zip`, `voice-demo.zip`, `SHA256SUMS.txt`.

### Локализация и брендинг

* Название: **VirtualLive** (в UI, README, установщике, ярлыках). Упоминания
  «RVC Voice Changer» / «AI Face Swap» как названий продукта заменить на
  «VirtualLive — голос» и «VirtualLive — замена лиц» (внутри подзаголовков
  можно пояснять «RVC v2» / «InsightFace inswapper»).
* README: русский основной + английский раздел/файл `README.md` (EN) +
  `README_RU.md` (RU) — или один `README.md` с переключателем. Обязательно:
  что это, возможности, установка Windows/macOS/Linux, требования (Colab
  аккаунт, GPU), первый запуск (вкладка «Установка»), драйверы, приватность и
  безопасность (нет ключей/аккаунтов/голосов в репо; свои аккаунты; токены
  локально), лицензия и третьи стороны (VB-Cable, BlackHole, PipeWire,
  вендоренный DLC 2.2 под AGPL-3.0 + legacy-режимы маски, InsightFace,
  RVC/ContentVec/RMVPE), ограничения и честность (macOS/Linux собраны CI,
  проверены базово; Windows проверен).
* `LICENSE` — **AGPL-3.0** (полный текст, идентичен `faceswap/dlc/LICENSE`;
  ранее был GPL-3.0), `NOTICE.md` (происхождение DLC, переход GPL-3.0 →
  AGPL-3.0, модели не входят, «no warranty / no data collection / ваша
  ответственность»), `THIRD_PARTY.md` (в §4 — сервисы, включая GitHub
  Releases API для апдейтера), `PRIVACY.md` (разделы «No data collection /
  no telemetry», «Responsibility for use», обновления и управление
  аккаунтами), `SECURITY.md` (приватный отчёт, обновления/апдейтер, отзыв и
  удаление аккаунтов, «Bugs, accounts and your responsibility»),
  `CONTRIBUTING.md` (кратко; шаблоны issue/PR), `.gitignore` (уже есть,
  расширить; включает `faceswap/dlc_bundle.zip`). В README и THIRD_PARTY —
  явно указывать, что замена лиц использует вендоренный Deep-Live-Cam 2.2
  (AGPL-3.0), а старые формулировки «только идеи / код не включён»
  недопустимы. README/README_RU содержат: «Updates / Обновления», «Reporting
  bugs / Сообщение об ошибке», «License, open source, data and responsibility
  / Лицензия, открытый код, данные и ответственность», «Why Google Drive is
  not used / Почему Google Диск не используется» (честно: Drive использовался
  только в legacy training-ноутбуке для бэкапа чекпоинтов, удалён до v1.0.0;
  текущий транспорт — SSH-туннель и локальные файл-серверы 19000/19002), а
  также раздел «Rust и Python: что где работает и сколько ресурсов ест».
* `.github/ISSUE_TEMPLATE/`: `bug_report.yml` (версия, ОС, компонент, режим,
  шаги, ожидаемое/фактическое, логи, скриншоты, чекбоксы «убрал секреты» и
  «это не уязвимость»), `feature_request.yml`, `config.yml`
  (`blank_issues_enabled: false`; contact links: GitHub Security Advisories,
  SECURITY.md, PRIVACY.md, README; Discussions НЕ включены — ссылку не
  добавлять, пока они не включены). `.github/PULL_REQUEST_TEMPLATE.md` —
  чек-лист (секреты, smoke, документация, AGPL, CHANGELOG). Шаблоны —
  EN+RU; все относительные ссылки должны существовать.

## Что нельзя коммитить

Ключи/токены, `voice/accounts`, `voice/voices/<id>` (кроме `voices.json`),
`faceswap/models`, `cloud-pack`, `runtime`, `logs`, `cache`, `*.exe`/`*.zip`
артефакты, `faceswap/samples` (личные фото), `faceswap/outputs`,
`faceswap/dlc_bundle.zip` (собирается по требованию), все персональные
пути/емейлы/имена (`AkitaFI` — только в URL репозитория и ссылках;
`<USERPROFILE>`, `<email>`, `<speaker>`, `rvc_voice` как жёстко зашитый id —
убрать/обобщить; `tmpfiles.org`-ссылки — убрать).
