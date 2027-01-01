# VirtualLive MCP — AI speaks with your RVC voices

**Русский** | [English](#english)

MCP-сервер (Model Context Protocol) для **VirtualLive**: ИИ-ассистент (Claude Desktop, Cursor, DeepSeek Harness
или любой другой MCP-клиент) может **озвучивать текст** и **конвертировать аудио** вашими установленными
RVC-голосами — полностью локально, на вашем ПК.

```
текст ──► TTS (Windows SAPI / macOS say / Linux espeak-ng) ──► RVC-голос (ONNX, 48 кГц) ──► WAV / MP3
аудиофайл ───────────────────────────────────────────────────► RVC-голос (ONNX, 48 кГц) ──► WAV / MP3
```

* Только стандартная библиотека Python + уже установленные зависимости VirtualLive
  (`onnxruntime`, `numpy`, `scipy`, `soundfile`, `sounddevice`). Ничего дополнительно ставить **не нужно**.
* Движок — тот же `voice/rvc_onnx.py`, что и в приложении: DirectML (GPU) → CUDA (если рабочий) → CPU.
* Если локальный RVC-сервер приложения (`server_streaming.py` / `local_rvc_up.py`) уже запущен и прямой
  ONNX-путь недоступен, сервер автоматически конвертирует через его `POST /convert` (`127.0.0.1:8765/8767`).
* Всё локально: ни текст, ни аудио никуда не отправляются.

---

## 1. Что нужно

1. **VirtualLive с установленным голосом.** Голос ставится во вкладке **«Установка → Голоса»**
   (демо-голос, импорт `.zip`/папки, ссылка) или обучается во вкладке **«Голос → Создать голос»**.
   Голос — это папка `voice/voices/<id>/` с `voice.onnx` + `index.npy` (+ `rvc.json`).
   Голоса пользователя в репозиторий не входят.
2. **Базовые модели RVC** (`contentvec.onnx`, `rmvpe.onnx`, `mel_basis.npy`) в `cloud-pack/voice/` —
   ставятся вкладкой **«Установка → Модели → Базовые модели голоса»**.
3. **Python** из комплекта VirtualLive: `runtime\python\python.exe` (Windows) /
   `runtime/python/bin/python3` (macOS/Linux). Подойдёт и системный Python 3.10+ с теми же зависимостями.
4. **TTS** (для инструмента `speak`):
   * Windows — встроенный **SAPI** (`System.Speech`), офлайн; русские голоса обычно уже есть
     (`Microsoft Irina`, `Microsoft Pavel`), английские — `Microsoft Zira`.
   * macOS — `say` (голоса системы; русский — `Milena`/`Yuri`, если установлены: *Системные настройки →
     Специальные возможности → Речь → Голоса*).
   * Linux — `espeak-ng` или `espeak` (`sudo apt install espeak-ng`).

`convert_audio` работает и без TTS. `speak` без TTS вернёт понятную ошибку.

---

## 2. Подключение

Сервер запускается по stdio: клиент сам стартует процесс и общается с ним JSON-RPC 2.0 (newline-delimited).
**Рабочая папка (cwd) — корень VirtualLive** (папка с `app.py`), либо задайте переменную `VL_ROOT`.

Команда (Windows):

```
"C:\...\VirtualLive\runtime\python\python.exe" "C:\...\VirtualLive\mcp\virtuallive_mcp.py"
```

Для установленной сборки это обычно
`C:\Users\<вы>\AppData\Local\Programs\VirtualLive\runtime\python\python.exe`
и `C:\Users\<вы>\AppData\Local\Programs\VirtualLive\mcp\virtuallive_mcp.py`
(если папка `mcp` включена в сборку; если нет — положите `mcp/` рядом с `app.py` или запускайте из
dev-чекаута, указав `VL_ROOT` на папку с голосами/моделями).

### Claude Desktop

`claude_desktop_config.json` (Windows: `%APPDATA%\Claude\claude_desktop_config.json`,
macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`), в секцию `mcpServers`:

```json
{
  "mcpServers": {
    "virtuallive": {
      "command": "C:\\Users\\user\\AppData\\Local\\Programs\\VirtualLive\\runtime\\python\\python.exe",
      "args": ["C:\\Users\\user\\AppData\\Local\\Programs\\VirtualLive\\mcp\\virtuallive_mcp.py"],
      "cwd": "C:\\Users\\user\\AppData\\Local\\Programs\\VirtualLive"
    }
  }
}
```

Перезапустите Claude Desktop. В списке инструментов появятся `list_voices`, `voice_status`,
`convert_audio`, `speak`, `set_default_voice`, `stop_playback`.

> Если `runtime\python\python.exe` — из вложенной сборки/песочницы и SAPI не видит голоса, см.
> [раздел 6 «TTS и уровень целостности»](#6-tts-и-уровень-целостности-windows). В обычной установке
> приложения (`%LOCALAPPDATA%\Programs\VirtualLive`) всё работает.

### Cursor

`.cursor/mcp.json` в проекте или `~/.cursor/mcp.json` — та же схема `mcpServers`:

```json
{
  "mcpServers": {
    "virtuallive": {
      "command": "C:\\Users\\user\\Documents\\VirtualLive\\runtime\\python\\python.exe",
      "args": ["C:\\Users\\user\\Documents\\VirtualLive\\mcp\\virtuallive_mcp.py"],
      "cwd": "C:\\Users\\user\\Documents\\VirtualLive"
    }
  }
}
```

### DeepSeek Harness (DSH)

DSH подключает MCP-серверы через `@deepseek-ai/dsh-mcp-client` (stdio). Добавьте запись в
`cordis.patch.yml` профиля (`$DSH_HOME/profiles/<name>/cordis.patch.yml`) или в отдельный `--patch`-файл:

```yaml
- insert:
    - id: mcp-virtuallive
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: virtuallive          # инструменты станут mcp__virtuallive__speak и т.д.
        transport: stdio
        command: C:\Users\<user>\AppData\Local\Programs\VirtualLive\runtime\python\python.exe
        args:
          - C:\Users\<user>\AppData\Local\Programs\VirtualLive\mcp\virtuallive_mcp.py
        cwd: C:\Users\<user>\AppData\Local\Programs\VirtualLive
        env: {}
        toolCallTimeoutMs: 300000        # первая загрузка модели 6–20 с, лучше с запасом
        startupTimeoutMs: 30000
```

Тогда в чате DSH можно просто попросить: «озвучь текст: Привет, как дела? голосом man_1» — модель вызовет
`mcp__virtuallive__speak`.

> DSH передаёт только «безопасные» переменные окружения (`PATH`, `USERPROFILE`, `APPDATA`, …) и удаляет
> `DSH_*`/секреты. Если голоса лежат не в `<root>/voice/voices`, задайте `VL_VOICES_DIR` в `env:` этой записи.
> Совместимость проверена с реальным клиентом DSH (`@deepseek-ai/dsh-mcp-client` 0.2.2 / SDK 2.2.0):
> он предлагает `2025-11-25`, сервер его принимает и эхом возвращает; `initialize`, `tools/list`,
> `tools/call` работают, инструменты видны как `mcp__virtuallive__*`.

### Любой другой MCP-клиент

* Транспорт — **stdio**, сообщения — JSON-RPC 2.0, по одному JSON на строку (`\n`), UTF-8.
  `Content-Length`-фрейминг не используется (это стандарт MCP stdio).
* Поддерживаются `initialize` (эхо запрошенной версии из `2025-11-25`, `2025-06-18`, `2025-03-26`,
  `2024-11-05`, `2024-10-07`; иначе `2025-03-26`), `notifications/initialized`, `ping`, `tools/list`,
  `tools/call`; неизвестный метод → `-32601`; некорректные параметры → `-32602`.
* `serverInfo`: `{"name": "virtuallive", "version": "1.3.0"}`, `capabilities.tools`.
* Вся диагностика — в **stderr**; stdout занят только протоколом.
* `tools/call` синхронный (один запрос за раз): первый вызов с новым голосом загружает модель.
* Попробовать без клиента:

  ```
  runtime\python\python.exe mcp\example_client.py --voice man_1
  runtime\python\python.exe mcp\virtuallive_mcp.py --check     # JSON-статус движка
  ```

### Переменные окружения

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `VL_ROOT` | родитель `mcp/` | корень VirtualLive (папка с `app.py`) |
| `VL_VOICES_DIR` | `<root>/voice/voices` | библиотека голосов (там же `voices.json`) |
| `VL_MODELS_DIR` / `VL_BASE_MODELS_DIR` | `<root>/cloud-pack/voice` | базовые модели RVC |
| `VL_MCP_OUT_DIR` | `<root>/cache/mcp` | куда пишутся результаты по умолчанию |
| `VL_MCP_ENGINE` | `auto` | `auto` (ONNX → сервер), `direct` (только ONNX), `server` (только HTTP-сервер) |
| `VL_MCP_PROVIDER` | `auto` | `auto`, `dml` (DirectML), `cuda`, `cpu` |
| `VL_MCP_SERVER_URL` | — | адрес локального RVC-сервера (иначе ищутся `127.0.0.1:8765` и `:8767`) |
| `VL_MCP_MAX_TEXT` | `3000` | макс. длина текста для `speak`, символов |
| `VL_MCP_MAX_AUDIO_SECONDS` | `600` | макс. длительность входного аудио, с |
| `VL_MCP_TTS_VOICE` | — | явный голос TTS (например, `Microsoft Irina` или `Microsoft Pavel`) |
| `VL_MCP_TTS_RATE` | `0` | скорость TTS, −10…10 |
| `VL_MCP_TTS_LANG` | `auto` | `auto` (кириллица/латиница), `ru`, `en` |
| `VL_MCP_PLAY_DEVICE` | устройство по умолчанию | устройство вывода для `speak(play=true)` |
| `VL_MCP_PLAY_GAIN` | `0.9` | громкость воспроизведения |
| `VL_MCP_MAX_CACHED_VOICES` | `2` | сколько голосов держать в памяти (LRU) |
| `VL_MCP_POWERSHELL` | авто (`pwsh`, затем `powershell.exe`) | конкретный PowerShell для SAPI |
| `VL_MCP_INDEX_RATE` | `1.0` | `index_rate` RVC (0–1) |
| `VL_MCP_KEEP_TEMP` | `0` | `1` — не удалять временные WAV TTS (отладка) |
| `VL_MCP_DEBUG` | `0` | `1` — подробный лог в stderr |

Пример: `set VL_VOICES_DIR=D:\my_voices` (Windows) или `export VL_VOICES_DIR=~/my_voices` (macOS/Linux).

---

## 3. Инструменты

Имена — как в `tools/list`. В DSH/Claude они могут отображаться с префиксом сервера
(`mcp__virtuallive__speak`). Результат каждого инструмента: `content` — текстовое резюме + JSON с полями
(машиночитаемо), `isError` — признак ошибки.

### `list_voices` `{}`

Установленные голоса: `id`, `name`, `default`, `base`, `epochs`, `f0_median`, `register`.

Пример ответа (резюме): «Установлено голосов: 3 (по умолчанию: man_1). Доступные id: girl_1, man_1, …».

### `voice_status` `{}`

Готовность движка: базовые модели, число голосов, доступность локального RVC-сервера, провайдеры
`onnxruntime` (DirectML/CUDA/CPU), TTS-движок и голоса, загруженные в память пайплайны, уровень
целостности процесса (Windows). Удобно вызывать, если что-то не работает.

### `convert_audio`

| Параметр | Тип | Обяз. | Описание |
|---|---|---|---|
| `input` | string | да | путь к аудио (wav/mp3/flac/ogg/m4a; относительный — от корня VirtualLive) |
| `voice` | string | нет | id из `list_voices` (или отображаемое имя); по умолчанию — голос из реестра |
| `output` | string | нет | путь к файлу `.wav`/`.mp3` или существующей папке; по умолчанию `<cache>/mcp/convert_<voice>_<время>.wav` |
| `pitch` | number | нет | сдвиг в полутонах, −24…24. **Не указывайте** — авто-подстройка под голос (см. ниже); `0` — сохранить высоту источника |
| `format` | string | нет | `wav` или `mp3`; по умолчанию — по расширению `output`, иначе `wav` |

Возвращает: `output`/`saved_to` (абсолютный путь), `duration_s`, `sample_rate` (48000), `format`, `voice`,
`pitch_applied`, `pitch_mode` (`auto`/`manual`/`server_default`), `source_f0_hz`, `target_f0_hz`, `conversion`
(`engine`, `providers`, `load_sec`, `convert_sec`), `input`.

Пример: `convert_audio {"input": "C:\\audio\\speech.wav", "voice": "girl_1", "format": "mp3"}`.

### `speak`

| Параметр | Тип | Обяз. | Описание |
|---|---|---|---|
| `text` | string | да | текст (UTF-8), 1…3000 символов; пустой — ошибка |
| `voice` | string | нет | id голоса; по умолчанию — голос из реестра |
| `pitch` | number | нет | полутона −24…24; **не указывайте** — авто-подстройка; `0` — оставить высоту TTS |
| `output` | string | нет | файл `.wav`/`.mp3` или папка; по умолчанию `<cache>/mcp/speak_<voice>_<время>.wav` |
| `format` | string | нет | `wav` или `mp3` |
| `play` | boolean | нет | `true` — воспроизвести результат на устройстве вывода по умолчанию (не блокирует ответ) |
| `rate` | number | нет | скорость TTS, −10…10 (0 — обычная) |
| `tts_voice` | string | нет | явный голос TTS, например `Microsoft Irina`, `Microsoft Pavel`, `Microsoft Zira Desktop` |

Логика: язык TTS определяется по тексту (кириллица → русский голос, латиница → английский; `VL_MCP_TTS_LANG`
— принудительно). Для русского текста с латинскими словами («Привет, это VirtualLive») выбирается русский
голос. Если русского голоса нет, сервер **всё равно озвучит** текст голосом по умолчанию и честно напишет об
этом в `tts.warning` / `tts.language_matched=false`. Если задан явный `tts_voice` другого языка, чем текст,
голос используется как просили, но `language_matched=false` и в `tts.warning` будет предупреждение. Если TTS
недоступен (например, SAPI под Low integrity) — `isError: true` с объяснением.

Возвращает: `output`/`saved_to`, `duration_s`, `sample_rate` (48000), `format`, `voice`, `text`, `tts`
(`engine`, `voice`, `culture`, `language`, `language_matched`, `warning`, `wav_duration_s`, …),
`pitch_applied`, `pitch_mode`, `played`, `play_error`, `conversion`, `total_sec`.

Примеры запросов к ассистенту:
* «Озвучь текст: Привет, как дела? голосом girl_1»
* «Скажи "Hello, this is VirtualLive" голосом man_1 и сохрани в D:\\out\\hello.mp3»
* «Озвучь: Доброе утро! — и проиграй» (`play: true`)

### `set_default_voice` `{"voice": "<id>"}`

Меняет голос по умолчанию в `voice/voices/voices.json` (его используют `speak`/`convert_audio` без `voice`
и само приложение). Требует id из `list_voices`.

### `stop_playback` `{}`

Останавливает воспроизведение, запущенное `speak(play=true)`.

---

## 4. Авто-подстройка высоты (pitch)

RVC-голос обучен на определённом диапазоне (в `rvc.json` — `f0_median`, например 248.8 Гц). Если подать
на вход голос другой высоты (TTS-голос, другой диктор), результат будет звучать «не тем» голосом.
Поэтому при **опущенном** `pitch` сервер:

1. оценивает медианную высоту источника (автокорреляция по 40-мс окнам, 60–500 Гц);
2. считает сдвиг `12·log2(f0_голоса / f0_источника)` (в пределах ±12 полутонов, шаг 0.5);
3. конвертирует с этим сдвигом и возвращает `pitch_applied`, `pitch_mode: "auto"`, `source_f0_hz`,
   `target_f0_hz`.

Пример из smoke-теста: TTS `Microsoft Irina` (180.6 Гц) → голос `man_1` (136.2 Гц) → `pitch −5.0 st`.
Хотите «как есть» — передайте `pitch: 0`; свой сдвиг — число полутонов.

> В режиме `http_server` (через запущенный локальный RVC-сервер) pitch задаётся настройкой сервера: сервер
> применяет свой `pitch`, а в ответе будет `pitch_mode: "server_default"` и предупреждение, если запрошен
> другой сдвиг.

---

## 5. Производительность и кэширование

* Модель голоса + базовые модели загружаются один раз (~6–20 с на T600 4 ГБ, DirectML; на CPU дольше) и
  кэшируются в процессе. Первый `speak`/`convert_audio` — медленный, последующие — быстрые:
  * DirectML (runtime python): загрузка ~6–13 с, конвертация 3-секундного фрагмента ~0.9–1.5 с после прогрева;
  * CUDA (системный Python с torch/CUDA): загрузка ~8–10 с, конвертация ~1.3 с;
  * CPU: конвертация ~3–4 с на 3 с аудио.
* В памяти держатся до `VL_MCP_MAX_CACHED_VOICES` (по умолчанию 2) голосов; остальные вытесняются (LRU).
* Ограничения: текст ≤ 3000 символов за вызов, входное аудио ≤ 600 с (настраивается).
* Если локальный RVC-сервер (`127.0.0.1:8765/8767`) уже запущен, `voice_status` его покажет; при
  `VL_MCP_ENGINE=server` конвертация идёт через него (голос переключается через `POST /voice?id=…`).

---

## 6. TTS и уровень целостности (Windows)

Windows SAPI (`System.Speech.Synthesis`) **не видит установленные голоса**, если процесс запущен с
**низким уровнем целостности** (Low integrity, `S-1-16-4096`) — например, из песочницы/ограниченного токена
или из папки, помеченной Low. Симптом: `SelectVoice: "No voice installed on the system or none available
with the current security setting."`

* Установленное приложение VirtualLive живёт в `%LOCALAPPDATA%\Programs\VirtualLive` и работает с обычным
  (Medium) уровнем — там SAPI **работает**. MCP-сервер, запущенный из той же папки/сессии, тоже работает.
* Проверить уровень: `voice_status` → поле `tts.integrity` (`{"level": "Medium", ...}` — всё хорошо;
  `"Low"` — SAPI будет недоступен).
* Если вы запускаете сервер из ограниченной среды (песочница, CI, dev-папка с Low-меткой): возьмите
  системный Python (`C:\Users\<вы>\AppData\Local\Programs\Python\Python311\python.exe`) или запустите
  из обычного пользовательского сеанса. Учтите: дочерний процесс **наследует** уровень целостности
  родителя, поэтому запуск Medium-IL Python **из** Low-IL процесса не поможет — запускать нужно снаружи.
* `convert_audio` от уровня целостности не зависит и работает в обоих случаях.
* Настройка голосов SAPI: *Параметры → Время и язык → Речь → Управление голосами* (или
  `Add-Type -AssemblyName System.Speech` для просмотра списка). Сервер видит голоса, которые видит
  `pwsh` 7 **и** Windows PowerShell 5.1 (их наборы могут различаться — сервер пробует оба).
* Явный голос: `tts_voice` или `VL_MCP_TTS_VOICE` (префикс, например `Microsoft Pavel`).

---

## 7. Устранение неполадок

| Симптом | Причина / решение |
|---|---|
| `Голоса не установлены` | Установите голос во вкладке «Установка → Голоса» или обучите; проверьте `VL_VOICES_DIR` и `list_voices` |
| `НЕТ базовых моделей RVC` / `базовые модели RVC не установлены` | Вкладка «Установка → Модели → Базовые модели голоса»; файлы должны лежать в `cloud-pack/voice/` (`contentvec.onnx`, `rmvpe.onnx`, `mel_basis.npy`) |
| `TTS (SAPI) не сработал: ... No voice installed ...` | Low integrity (см. раздел 6) или в системе нет голосов SAPI; проверьте `voice_status → tts` |
| `TTS (SAPI) не сработал: no SAPI voice for culture ru-RU` | Нет русского голоса SAPI. Установите русский язык/голос в параметрах Windows или задайте `tts_voice`; без русского голоса сервер озвучит голосом по умолчанию с предупреждением |
| `Не удалось прочитать аудиофайл` | Формат не поддержан `soundfile` и не найден `ffmpeg` (`imageio_ffmpeg` обычно в runtime). Используйте wav/mp3/flac/ogg |
| Первый вызов «висит» 10–30 с | Загружается модель голоса; это нормально. Увеличьте `toolCallTimeoutMs` в MCP-клиенте (например, 300000) |
| `Не удалось конвертировать аудио ... direct: ...` | Смотрите stderr-лог сервера (`VL_MCP_DEBUG=1`). Часто помогает `VL_MCP_PROVIDER=cpu` или запуск локального RVC-сервера + `VL_MCP_ENGINE=server` |
| `onnxruntime НЕДОСТУПЕН` | Запустите сервер интерпретатором VirtualLive (`runtime\python\python.exe`), где `onnxruntime` установлен |
| Кириллица в путях/выводе «кракозябрами» | Консоль клиента не в UTF-8; сервер пишет JSON в UTF-8. В Windows PowerShell: `chcp 65001` или `[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)` |
| `speak` не слышно при `play=true` | Проверьте устройство вывода (`VL_MCP_PLAY_DEVICE`), громкость; `play_error` в ответе |
| Инструменты не появились в клиенте | Проверьте `cwd`/`VL_ROOT`, абсолютные пути в `command`/`args`, что `python.exe` существует; запустите `python mcp\virtuallive_mcp.py --check` и `example_client.py` для проверки |

Проверка «вручную»:

```
runtime\python\python.exe mcp\virtuallive_mcp.py --check
runtime\python\python.exe mcp\smoke_mcp.py --voice man_1
C:\Users\<вы>\AppData\Local\Programs\Python\Python311\python.exe mcp\example_client.py --voice man_1
```

`smoke_mcp.py` проверяет протокол (initialize/ping/tools/list/ошибки), `list_voices`, `voice_status`,
`speak` (русский текст), валидность WAV/MP3 (через `soundfile`/`wave`) и `convert_audio`. Если процесс
запущен с Low integrity, `speak` помечается `[SKIP]` с объяснением, а остальное тестируется; на обычной
машине (Medium integrity) проходят все 14 проверок.

---

## 8. Приватность и лицензии

* **Всё локально.** Сервер не делает сетевых запросов (кроме `GET/POST` на `127.0.0.1` для локального
  RVC-сервера, если он запущен). Ни текст, ни аудио не покидают ваш ПК.
* **Голоса — ваша ответственность.** Модели голосов устанавливаются пользователем (демо-голос, импорт,
  обучение). Используйте только голоса, на которые у вас есть право/согласие диктора; не выдавайте
  синтезированную речь за реального человека и не нарушайте закон о персональных данных/голосовых правах.
  Проект не публикует и не распространяет голоса пользователей.
* Код VirtualLive распространяется под **AGPL-3.0** (см. корневой `LICENSE` и `NOTICE.md`;
  проект включает вендоренный Deep-Live-Cam 2.2 в `faceswap/dlc/`); MCP-сервер — часть проекта.
  Сторонние компоненты: RVC / ContentVec / RMVPE / HiFi-GAN, `onnxruntime` (MIT), `soundfile`/libsndfile
  (LGPL), `sounddevice`/PortAudio (MIT), `scipy`/`numpy` (BSD), `imageio-ffmpeg`/FFmpeg (LGPL/GPL по
  сборке), Windows SAPI (системный компонент). Подробнее — в корневом `THIRD_PARTY.md`.

---

## 9. Файлы

```
mcp/
├── virtuallive_mcp.py   # MCP-сервер (stdio, stdlib + зависимости VirtualLive)
├── example_client.py    # минимальный клиент (stdlib) — демонстрация и отладка
├── smoke_mcp.py         # smoke-тест: протокол + голоса + speak + convert_audio (PASS/FAIL)
└── README.md            # этот файл
```

Выходные файлы по умолчанию: `cache/mcp/` (в `.gitignore`). Временные файлы TTS — `cache/mcp/_tmp/`
(удаляются; `VL_MCP_KEEP_TEMP=1` — оставить).

---

## English

**English** | [Русский](#virtuallive-mcp--ai-speaks-with-your-rvc-voices)

An MCP (Model Context Protocol) server for **VirtualLive**: an AI assistant (Claude Desktop, Cursor,
DeepSeek Harness, or any MCP client) can **voice text** and **convert audio** with the user's installed
RVC voices — entirely locally.

```
text  ──► TTS (Windows SAPI / macOS say / Linux espeak-ng) ──► RVC voice (ONNX, 48 kHz) ──► WAV / MP3
audio ────────────────────────────────────────────────────────► RVC voice (ONNX, 48 kHz) ──► WAV / MP3
```

Uses only the Python standard library plus VirtualLive's existing dependencies
(`onnxruntime`, `numpy`, `scipy`, `soundfile`, `sounddevice`); nothing extra to install. The engine is the
app's own `voice/rvc_onnx.py` (DirectML GPU → CUDA if usable → CPU); if a local RVC streaming server is
running (`server_streaming.py` / `local_rvc_up.py` on `127.0.0.1:8765/8767`) and direct ONNX is
unavailable, the server falls back to its `POST /convert`. Nothing is uploaded.

### Requirements

1. VirtualLive with an installed voice (**Install → Voices** tab: demo voice, zip/folder import, URL, or
   train a voice in the **Voice → Create voice** tab). A voice is `voice/voices/<id>/` with `voice.onnx` +
   `index.npy`. User voices are never shipped in the repository.
2. Base RVC models (`contentvec.onnx`, `rmvpe.onnx`, `mel_basis.npy`) in `cloud-pack/voice/` — installed
   from **Install → Models → Base voice models**.
3. Python: `runtime\python\python.exe` (Windows) / `runtime/python/bin/python3` (macOS/Linux), or a system
   Python 3.10+ with the same packages.
4. TTS for `speak`: Windows SAPI (`System.Speech`, offline; usually `Microsoft Irina`/`Microsoft Pavel` for
   Russian, `Microsoft Zira` for English); macOS `say`; Linux `espeak-ng`/`espeak`.

`convert_audio` works without TTS; `speak` then reports a clear error.

### Connect

The server uses **stdio** transport: newline-delimited JSON-RPC 2.0, UTF-8, **cwd = VirtualLive root** (or
set `VL_ROOT`). Command:

```
"C:\...\VirtualLive\runtime\python\python.exe" "C:\...\VirtualLive\mcp\virtuallive_mcp.py"
```

**Claude Desktop** (`%APPDATA%\Claude\claude_desktop_config.json` on Windows,
`~/Library/Application Support/Claude/claude_desktop_config.json` on macOS):

```json
{
  "mcpServers": {
    "virtuallive": {
      "command": "C:\\Users\\user\\AppData\\Local\\Programs\\VirtualLive\\runtime\\python\\python.exe",
      "args": ["C:\\Users\\user\\AppData\\Local\\Programs\\VirtualLive\\mcp\\virtuallive_mcp.py"],
      "cwd": "C:\\Users\\user\\AppData\\Local\\Programs\\VirtualLive"
    }
  }
}
```

**Cursor**: same shape in `.cursor/mcp.json` or `~/.cursor/mcp.json`.

**DeepSeek Harness** (`cordis.patch.yml` of the profile or a `--patch` file):

```yaml
- insert:
    - id: mcp-virtuallive
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        serverName: virtuallive          # tools become mcp__virtuallive__speak etc.
        transport: stdio
        command: C:\Users\<user>\AppData\Local\Programs\VirtualLive\runtime\python\python.exe
        args:
          - C:\Users\<user>\AppData\Local\Programs\VirtualLive\mcp\virtuallive_mcp.py
        cwd: C:\Users\<user>\AppData\Local\Programs\VirtualLive
        env: {}
        toolCallTimeoutMs: 300000        # first call loads the model (6-20 s)
        startupTimeoutMs: 30000
```

DSH's bundled client (SDK 2.2.0) offers protocol `2025-11-25`; the server accepts and echoes it (verified
against the real client: `initialize`, `tools/list`, `tools/call` succeed, tools are exposed as
`mcp__virtuallive__*`). DSH strips `DSH_*`/credential-like variables; add `VL_VOICES_DIR` to `env:` if your
voices live elsewhere.

Any other MCP client: stdio, newline-delimited JSON-RPC 2.0; supports `initialize` (echoes a requested
version from `2025-11-25`, `2025-06-18`, `2025-03-26`, `2024-11-05`, `2024-10-07`, else `2025-03-26`),
`notifications/initialized`, `ping`, `tools/list`, `tools/call`; unknown method → `-32601`; bad params →
`-32602`; `serverInfo` = `{"name": "virtuallive", "version": "1.3.0"}`; all logs go to stderr.

### Tools

| Tool | Arguments | Result |
|---|---|---|
| `list_voices` | `{}` | installed voices: `id`, `name`, `default`, `base`, `epochs`, `f0_median`, `register` |
| `voice_status` | `{}` | base models, voices count, local RVC server probe, onnxruntime providers, TTS engine/voices, cached pipelines, process integrity level |
| `convert_audio` | `input` (required), `voice`, `output`, `pitch`, `format` (`wav`/`mp3`) | output path, `duration_s`, `sample_rate` 48000, voice, pitch info, engine info |
| `speak` | `text` (required, 1…3000 chars), `voice`, `pitch`, `output`, `format`, `play`, `rate` (−10…10), `tts_voice` | output path, `duration_s`, TTS voice/culture/language, pitch info, `played`, engine info |
| `set_default_voice` | `voice` (required) | updates `voice/voices/voices.json` default |
| `stop_playback` | `{}` | stops `speak(play=true)` playback |

Results are `{"content": [{"type": "text", "text": "summary"}, {"type": "text", "text": "<json>"}],
"isError": bool}`. Summaries are in Russian (the project's primary language); the second block is
machine-readable JSON.

Examples: "озвучь текст: Привет, как дела? голосом girl_1" → `speak {"text": "Привет, как дела?",
"voice": "girl_1"}`; "say hello in man_1 and save to D:\out\hello.mp3" → `speak {"text": "hello",
"voice": "man_1", "output": "D:\\out\\hello.mp3"}`; convert a file → `convert_audio {"input":
"C:\\a.wav", "voice": "man_1"}`.

### Pitch, performance, environment

* **Pitch auto-matching**: omit `pitch` and the server estimates the source f0, shifts it to the voice's
  `f0_median` (clamped ±12 semitones, rounded to 0.5) and reports `pitch_applied` / `pitch_mode: "auto"`;
  pass `pitch: 0` to keep the source pitch or a number to force a shift. Known limitation: the HTTP-server
  fallback uses the server's own configured pitch.
* **Performance**: the voice + base models load once (6–20 s; on DirectML ~6–13 s, then ~0.9–1.5 s for a 3 s
  clip; CPU ~3–4 s per 3 s). Up to `VL_MCP_MAX_CACHED_VOICES` (default 2) pipelines are kept in memory.
* **Env vars**: `VL_ROOT`, `VL_VOICES_DIR`, `VL_MODELS_DIR`/`VL_BASE_MODELS_DIR`, `VL_MCP_OUT_DIR`
  (default `<root>/cache/mcp`), `VL_MCP_ENGINE` (`auto`/`direct`/`server`), `VL_MCP_PROVIDER`
  (`auto`/`dml`/`cuda`/`cpu`), `VL_MCP_SERVER_URL`, `VL_MCP_MAX_TEXT` (3000),
  `VL_MCP_MAX_AUDIO_SECONDS` (600), `VL_MCP_TTS_VOICE`, `VL_MCP_TTS_RATE`, `VL_MCP_TTS_LANG`,
  `VL_MCP_PLAY_DEVICE`, `VL_MCP_PLAY_GAIN`, `VL_MCP_POWERSHELL`, `VL_MCP_INDEX_RATE`,
  `VL_MCP_KEEP_TEMP`, `VL_MCP_DEBUG`.
* **Windows SAPI and integrity level**: SAPI voices are invisible to a process running at **Low integrity**
  (sandbox/restricted token), with the error *"No voice installed on the system or none available with the
  current security setting"*. The installed app (`%LOCALAPPDATA%\Programs\VirtualLive`) runs at Medium and
  works; a child process inherits the parent's integrity level, so launching a Medium-IL Python from a
  Low-IL process does not help — start from a normal user session. `voice_status → tts.integrity` shows the
  level. `convert_audio` is unaffected.
* **Troubleshooting**: run `python mcp/virtuallive_mcp.py --check` for a JSON status;
  `python mcp/smoke_mcp.py --voice <id>` runs the full pass/fail check (protocol, voices, speak, WAV/MP3
  validation, convert); `python mcp/example_client.py` demonstrates a client. First call being slow is the
  model load — raise the client's tool-call timeout.
* **Privacy/licensing**: everything is local (only `127.0.0.1` calls to an already-running local RVC
  server). Voices are user-installed: use only voices you have the right/consent to use, never impersonate
  real people, and respect voice/personal-data law. The project ships no user voices. Code is AGPL-3.0 (see
  root `LICENSE` and `NOTICE.md`); the project includes vendored Deep-Live-Cam 2.2 in `faceswap/dlc/`. See
  `THIRD_PARTY.md` for RVC/ContentVec/RMVPE/HiFi-GAN, onnxruntime, soundfile, sounddevice,
  scipy/numpy, imageio-ffmpeg/FFmpeg and Windows SAPI.
