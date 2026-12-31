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
│   └── shell.py           # окно VirtualLive: сайдбар + три вкладки
├── voice/                 # движок и UI голоса (RVC v2 ONNX + Colab T4 + локально)
│   ├── voice_tab.py       # VoiceTab(ctk.CTkFrame)  — встраиваемая вкладка «Голос»
│   ├── ui_modern.py       # построение UI вкладки (build(app, parent))
│   ├── colab_runtime.py   # Colab: аккаунты, T4, туннель, bootstrap, голоса
│   ├── server_streaming.py, rvc_onnx.py, local_rvc_up.py, ...
│   ├── rvc-client-rs/     # Rust-клиент (микрофон → сервер → виртуальный кабель)
│   └── tools/login_helper.py  # OAuth вход в Google-аккаунт (loopback)
├── faceswap/              # движок и UI замены лиц (InsightFace/inswapper, DLC-look)
│   ├── fs_tab.py          # FaceSwapTab(ctk.CTkFrame) — вкладка «Замена лиц»
│   ├── engine.py, webcam_live.py, fs_service.py, shared_backend.py, ...
│   └── requirements*.txt  # зависимости по ОС
├── assets/                # иконки (virtuallive.ico / .png)
├── docs/                  # документация, лицензии
├── packaging/             # Inno Setup (.iss), .deb, .pkg/.dmg, скрипты сборки
├── scripts/               # aux-скрипты (установка вирт. кабеля Linux и т.п.)
├── .github/workflows/     # CI: сборка релизов для Windows/Linux/macOS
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
  лежат в `faceswap/models` и доступны по 19000 (корень = WS).
* Базовые модели RVC (`contentvec.onnx`, `rmvpe.onnx`, `mel_basis.npy`) — в
  релизе как `vl-base-models.zip`.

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
6. **О программе**: версия, ссылка на GitHub, лицензия, папки (открыть),
   «Проверить обновления» не обязательно.

Все долгие действия — в отдельных потоках, UI не блокируется; прогресс и
логи в виджетах; отмена загрузок; ошибки показывать текстом (messagebox).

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
  filename}` — демо-голос из релиза (`.../releases/download/v1.1.0/voice-demo.zip`).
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
  скачиваемый из `[Code]`), после — вопрос о перезагрузке. `[Run]` — запуск
  `app.py` через `VirtualLive.exe` (лаунчер) после установки.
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
* Релиз `v1.1.0` ассеты: `VirtualLive-Setup-1.1.0.exe`,
  `VirtualLive-1.1.0-linux-x64.tar.gz`, `VirtualLive-1.1.0-linux-amd64.deb`,
  `VirtualLive-1.1.0-macos-arm64.dmg`, `VirtualLive-1.1.0-macos-x64.dmg` (если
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
  локально), лицензия и третьи стороны (VB-Cable, BlackHole, PipeWire, DLC
  AGPL, InsightFace, RVC/ContentVec/RMVPE), ограничения и честность
  (macOS/Linux собраны CI, проверены базово; Windows проверен).
* `LICENSE` (GPL-3.0 — уже применён GitHub), `THIRD_PARTY.md`, `SECURITY.md`,
  `CONTRIBUTING.md` (кратко), `.gitignore` (уже есть, расширить).

## Что нельзя коммитить

Ключи/токены, `voice/accounts`, `voice/voices/<id>` (кроме `voices.json`),
`faceswap/models`, `cloud-pack`, `runtime`, `logs`, `cache`, `*.exe`/`*.zip`
артефакты, `faceswap/samples` (личные фото), `faceswap/outputs`, все
персональные пути/емейлы/имена (`AkitaFI` — только в URL репозитория и
ссылках; `<USERPROFILE>`, `<email>`, `<speaker>`, `rvc_voice` как жёстко
зашитый id — убрать/обобщить; `tmpfiles.org`-ссылки — убрать).
