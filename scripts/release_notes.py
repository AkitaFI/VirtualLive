#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build GitHub Release notes body for a VirtualLive version.

The body is generated from the CHANGELOG.md section for that version plus a
standard installation / asset / honest-status block, so every new release gets
complete notes automatically (the release workflow writes them to the GitHub
Release after all assets are attached).

Usage:
    python scripts/release_notes.py --version 1.1.0 --out out/release_body.md
    python scripts/release_notes.py --version 1.1.0 --publish   # PATCH GitHub release
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request

REPO_URL = "https://github.com/AkitaFI/VirtualLive"

INSTALL = """## Установка

- **Windows**: скачайте `VirtualLive-Setup-{v}.exe` и запустите. Установщик распакует приложение, предложит установить драйвер виртуального кабеля VB-Cable (официальный пакет с vb-audio.com), при необходимости попросит перезагрузиться и создаст ярлык на рабочем столе. Если VB-Cable уже установлен — драйвер не скачивается и перезагрузка не предлагается.
- **macOS**: `VirtualLive-{v}-macos-arm64.dmg` (Apple Silicon) / `VirtualLive-{v}-macos-x64.dmg` (Intel); внутри `.app` + «Установить VirtualLive.command». Сборка не нотаризована — первый запуск через правый клик → «Открыть».
- **Linux**: `VirtualLive-{v}-linux-x64.tar.gz` (`./VirtualLive/install.sh`) или `VirtualLive-{v}-linux-amd64.deb` (`sudo apt install ./…deb`, затем `virtuallive`).
- **Контрольные суммы**: `SHA256SUMS.txt`.

## Демо-материалы (отдельные ассеты релиза)

- `vl-base-models.zip` (~250 МБ) — базовые модели RVC (contentvec, rmvpe, mel_basis) для вкладки «Установка → Модели».
- `voice-demo.zip` (~121 МБ) — демо-голос «Amelia» (RVC v2, 48 кГц, TITAN Medium, 216 эпох).

Модели и голоса **не входят** в установщик и в репозиторий: их скачивает вкладка «Установка» (или они копируются из этого релиза).

## Честный статус

- Windows-установщик собирается и проверяется локально (распаковка, ярлык, запуск приложения, вкладка «Установка», локальная конвертация).
- Сборки macOS (arm64/x64) и Linux собираются в CI GitHub Actions; на реальных macOS/Linux они не запускались — возможны шероховатости.
- Модели InsightFace (inswapper/buffalo_l) — только для некоммерческих исследований; VB-Cable и BlackHole не входят в установщик и скачиваются с сайтов авторов.
- Лицензия проекта — **AGPL-3.0** (включает вендоренный Deep-Live-Cam 2.2 в `faceswap/dlc/`); см. `LICENSE`, `NOTICE.md`, `THIRD_PARTY.md`.

Подробно: [README_RU.md]({repo}/blob/main/README_RU.md) · [README.md]({repo}/blob/main/README.md) · [MCP]({repo}/blob/main/mcp/README.md) · [CHANGELOG.md]({repo}/blob/main/CHANGELOG.md)
"""


def changelog_section(version: str, changelog_path: str) -> str:
    """Extract the CHANGELOG body for `version` (without its heading)."""
    with open(changelog_path, "r", encoding="utf-8") as f:
        text = f.read()
    m = re.search(r"^## \[%s\][^\n]*\n(.*?)(?=^## \[|\Z)" % re.escape(version), text,
                  re.M | re.S)
    if not m:
        return ""
    body = m.group(1).strip("\n")
    # Drop trailing link-reference definitions that belong to the file footer.
    body = re.sub(r"\n\[[^\]]+\]:\s*\S+.*$", "", body, flags=re.S).rstrip()
    return body.strip()


def build_body(version: str, changelog_path: str, title: str = "") -> str:
    section = changelog_section(version, changelog_path)
    head = "# VirtualLive %s\n\n" % version
    if section:
        head += section + "\n\n"
    elif title:
        head += title + "\n\n"
    head += "---\n\n" + INSTALL.format(v=version, repo=REPO_URL)
    return head


def _api(path: str, token: str, method: str = "GET", payload: dict | None = None,
         raw_upload: tuple[str, str] | None = None):
    headers = {"Authorization": "Bearer " + token, "User-Agent": "virtuallive-release",
               "Accept": "application/vnd.github+json"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request("https://api.github.com" + path, data=data, headers=headers,
                                 method=method)
    with urllib.request.urlopen(req, timeout=60) as r:
        raw = r.read()
    return json.loads(raw.decode("utf-8")) if raw else {}


def publish(version: str, body_path: str, repo: str, token: str, tag: str = "") -> str:
    tag = tag or ("v" + version)
    with open(body_path, "r", encoding="utf-8") as f:
        body = f.read()
    rel = _api("/repos/%s/releases/tags/%s" % (repo, tag), token)
    Patch = _api("/repos/%s/releases/%d" % (repo, rel["id"]), token, method="PATCH",
                 payload={"name": "VirtualLive " + version, "body": body,
                          "draft": False, "prerelease": False})
    return Patch.get("html_url", "")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Generate / publish VirtualLive release notes")
    ap.add_argument("--version", required=True)
    ap.add_argument("--changelog", default="CHANGELOG.md")
    ap.add_argument("--out", default="")
    ap.add_argument("--title", default="")
    ap.add_argument("--publish", action="store_true", help="PATCH the GitHub Release body")
    ap.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", "AkitaFI/VirtualLive"))
    ap.add_argument("--tag", default="")
    a = ap.parse_args(argv)
    body = build_body(a.version, a.changelog, a.title)
    out = a.out or "release_body.md"
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        f.write(body)
    print("release notes: %s (%d chars, changelog=%s)" %
          (out, len(body), "yes" if changelog_section(a.version, a.changelog) else "no"))
    if a.publish:
        token = os.environ.get("GITHUB_TOKEN", "")
        if not token:
            print("ERROR: GITHUB_TOKEN is required for --publish", file=sys.stderr)
            return 2
        url = publish(a.version, out, a.repo, token, a.tag)
        print("published release notes:", url)
    return 0


if __name__ == "__main__":
    sys.exit(main())
