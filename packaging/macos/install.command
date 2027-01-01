#!/bin/bash
# "Установить VirtualLive.command" — double-click inside the DMG / extracted zip.
#
# Copies VirtualLive.app into ~/Applications (writable per-user location, so the
# app can keep voices, accounts, models and logs inside its own bundle), adds a
# shortcut on the Desktop, and launches the app.
#
# BlackHole 2ch is NOT installed here: open VirtualLive → «Установка» (Install)
# → «Драйверы» → «Установить BlackHole» (the official pkg is downloaded from
# existential.audio and installed with administrator rights).
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
APP_SRC="$HERE/VirtualLive.app"
DEST_DIR="$HOME/Applications"
DEST_APP="$DEST_DIR/VirtualLive.app"
DESKTOP_DIR="$HOME/Desktop"

if [ ! -d "$APP_SRC" ]; then
    echo "Не найден VirtualLive.app рядом с этим скриптом." >&2
    echo "VirtualLive.app not found next to this script." >&2
    exit 1
fi

echo "==> Устанавливаю VirtualLive в $DEST_APP"
mkdir -p "$DEST_DIR"
# Stop a running copy so the bundle can be replaced.
pkill -f "$DEST_APP/Contents/Resources/app/app.py" >/dev/null 2>&1 || true
pkill -f "VirtualLive.app/Contents/MacOS/VirtualLive" >/dev/null 2>&1 || true
sleep 1
# Preserve user data across upgrades/updates: voices, voice registry, accounts,
# models, settings, cache and logs live inside the app bundle; replacing the
# bundle wholesale would wipe them.  Keep a copy, replace the bundle, restore.
DATA_DIR="$DEST_APP/Contents/Resources/app"
USER_KEEP=""
if [ -d "$DATA_DIR/voice/voices" ] || [ -d "$DATA_DIR/voice/accounts" ] || \
   [ -d "$DATA_DIR/faceswap/models" ] || [ -d "$DATA_DIR/cloud-pack" ] || \
   [ -f "$DATA_DIR/voice/settings.json" ] || [ -d "$DATA_DIR/cache" ]; then
    USER_KEEP="$(mktemp -d "${TMPDIR:-/tmp}/vl_userdata.XXXXXX")"
    echo "==> Сохраняю пользовательские данные (голоса, аккаунты, модели)…"
    mkdir -p "$USER_KEEP/voice" "$USER_KEEP/faceswap" "$USER_KEEP/cloud-pack" "$USER_KEEP/cache" "$USER_KEEP/logs"
    [ -d "$DATA_DIR/voice/voices" ] && cp -a "$DATA_DIR/voice/voices/." "$USER_KEEP/voice/voices/" 2>/dev/null || true
    [ -d "$DATA_DIR/voice/accounts" ] && cp -a "$DATA_DIR/voice/accounts/." "$USER_KEEP/voice/accounts/" 2>/dev/null || true
    [ -d "$DATA_DIR/voice/voices_incoming" ] && cp -a "$DATA_DIR/voice/voices_incoming/." "$USER_KEEP/voice/voices_incoming/" 2>/dev/null || true
    [ -d "$DATA_DIR/voice/train_jobs" ] && cp -a "$DATA_DIR/voice/train_jobs/." "$USER_KEEP/voice/train_jobs/" 2>/dev/null || true
    [ -f "$DATA_DIR/voice/settings.json" ] && cp -a "$DATA_DIR/voice/settings.json" "$USER_KEEP/voice/" 2>/dev/null || true
    [ -d "$DATA_DIR/faceswap/models" ] && cp -a "$DATA_DIR/faceswap/models/." "$USER_KEEP/faceswap/models/" 2>/dev/null || true
    [ -d "$DATA_DIR/faceswap/samples" ] && cp -a "$DATA_DIR/faceswap/samples/." "$USER_KEEP/faceswap/samples/" 2>/dev/null || true
    [ -d "$DATA_DIR/cloud-pack" ] && cp -a "$DATA_DIR/cloud-pack/." "$USER_KEEP/cloud-pack/" 2>/dev/null || true
    [ -d "$DATA_DIR/cache" ] && cp -a "$DATA_DIR/cache/." "$USER_KEEP/cache/" 2>/dev/null || true
    [ -d "$DATA_DIR/logs" ] && cp -a "$DATA_DIR/logs/." "$USER_KEEP/logs/" 2>/dev/null || true
fi
rm -rf "$DEST_APP"
# ditto preserves permissions, symlinks and resource forks inside the runtime.
ditto "$APP_SRC" "$DEST_APP"
if [ -n "$USER_KEEP" ]; then
    echo "==> Возвращаю пользовательские данные…"
    mkdir -p "$DEST_APP/Contents/Resources/app/voice" "$DEST_APP/Contents/Resources/app/faceswap" \
             "$DEST_APP/Contents/Resources/app/cloud-pack" "$DEST_APP/Contents/Resources/app/cache" \
             "$DEST_APP/Contents/Resources/app/logs"
    ditto "$USER_KEEP/voice" "$DEST_APP/Contents/Resources/app/voice" 2>/dev/null || true
    ditto "$USER_KEEP/faceswap" "$DEST_APP/Contents/Resources/app/faceswap" 2>/dev/null || true
    ditto "$USER_KEEP/cloud-pack" "$DEST_APP/Contents/Resources/app/cloud-pack" 2>/dev/null || true
    ditto "$USER_KEEP/cache" "$DEST_APP/Contents/Resources/app/cache" 2>/dev/null || true
    ditto "$USER_KEEP/logs" "$DEST_APP/Contents/Resources/app/logs" 2>/dev/null || true
    rm -rf "$USER_KEEP"
fi

# Remove quarantine so Gatekeeper does not block the copied bundle on first run.
xattr -dr com.apple.quarantine "$DEST_APP" 2>/dev/null || true

# Ad-hoc sign after copying (the build already signed; re-sign in case the
# copy changed anything).
if command -v codesign >/dev/null 2>&1; then
    codesign --force --deep --sign - --timestamp=none "$DEST_APP" >/dev/null 2>&1 || true
fi

# Desktop shortcut (a symlink to the app bundle; Finder shows the app icon).
if [ -d "$DESKTOP_DIR" ]; then
    ln -sfn "$DEST_APP" "$DESKTOP_DIR/VirtualLive.app" 2>/dev/null || true
    echo "==> Ярлык на рабочем столе: $DESKTOP_DIR/VirtualLive.app"
fi

echo ""
echo "Готово! VirtualLive установлен в ~/Applications/VirtualLive.app."
echo "Первый запуск: откройте приложение и перейдите на вкладку «Установка» —"
echo "  • «Драйверы» → «Установить BlackHole» (виртуальный кабель, нужен пароль администратора);"
echo "  • «Модели» → «Скачать всё нужное»;"
echo "  • «Colab-аккаунты» → «Войти через Google…» (свой аккаунт)."
echo ""
echo "Если macOS пишет, что приложение от неизвестного разработчика:"
echo "  правый клик по VirtualLive.app → «Открыть» → «Открыть» (один раз)."
echo ""
read -r -p "Запустить VirtualLive сейчас? [Y/n] " ans || ans="y"
case "${ans:-y}" in
    [nN]*) echo "Запуск отменён. Запустите VirtualLive из ~/Applications."; exit 0 ;;
esac
open "$DEST_APP"
