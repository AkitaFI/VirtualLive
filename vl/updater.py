# -*- coding: utf-8 -*-
"""Update checker / downloader for VirtualLive.

Behaviour (v1.3.0):

* ``check_for_update(force=False)`` asks the GitHub Releases API for the latest
  published release, compares it with :data:`vl.paths.APP_VERSION` and returns
  a dict (never raises).  Results are cached for 24 h in the UI settings file
  (``cache/ui_settings.json``) so a startup check does not hit the network on
  every launch.
* The "check automatically" switch lives in the Install tab (and in the Inno
  Setup setup as a task): when ON, the app performs one background check at
  startup / when the Install tab is opened and shows a notice if a newer version
  exists.  Nothing is installed silently.
* ``download_update(info)`` downloads the platform installer to
  ``cache/updates/`` (resumable, cancellable) and verifies it against the
  release's ``SHA256SUMS.txt`` when that asset is present.
* ``apply_update(path)`` starts the downloaded installer on Windows
  (``/SILENT /SUPPRESSMSGBOXES /NORESTART``); the caller quits the app.
  Linux/macOS update by opening the release page (the user replaces the app).

Only public HTTPS endpoints are used: ``api.github.com`` and the release asset
URLs.  No data about the user is sent (a plain GET with a generic User-Agent).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

from . import downloads, paths

REPO = "AkitaFI/VirtualLive"
API_URL = os.environ.get("VL_UPDATE_API", "https://api.github.com/repos/%s/releases/latest" % REPO)
RELEASES_PAGE = "https://github.com/%s/releases" % REPO
USER_AGENT = "VirtualLive-Updater/1.0"
CHECK_INTERVAL_S = 24 * 3600          # cache age before an automatic re-check
RETRY_AFTER_FAIL_S = 3600             # do not hammer the API after a failure
DEFAULT_AUTO_CHECK = True
PREF_AUTO_CHECK = "auto_check_updates"
CACHE_KEY = "update_cache"

# Explicit state for "auto-update" in the installer (Inno Setup writes this
# key); a missing key means the default (ON), so old profiles keep checking.
PREF_AUTO_DOWNLOAD = "auto_download_updates"
DEFAULT_AUTO_DOWNLOAD = False
_SETTINGS_LOCK = threading.Lock()


# --------------------------------------------------------------------------- #
# settings (stored next to the language in cache/ui_settings.json)
# --------------------------------------------------------------------------- #
def _settings_path() -> str:
    try:
        from . import i18n

        return i18n.settings_path()
    except Exception:  # noqa: BLE001
        return os.path.join(paths.CACHE_DIR, "ui_settings.json")


def _read_all() -> dict:
    try:
        with open(_settings_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _write_all(data: dict, drop=()) -> None:
    """Read-modify-write the UI settings atomically (shared with language).

    A module lock + unique temp name keep concurrent updater calls (shell
    startup check + Install tab check/toggle) from clobbering each other or the
    language setting; the merge re-reads on disk so other keys are preserved.
    Keys listed in ``drop`` are removed (used by :func:`clear_cache`).
    """
    path = _settings_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with _SETTINGS_LOCK:
            try:
                cur = _read_all()
            except Exception:  # noqa: BLE001
                cur = {}
            cur.update(data)
            for k in drop or ():
                cur.pop(k, None)
            tmp = "%s.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cur, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
    except Exception:  # noqa: BLE001
        pass


def _get_bool(data: dict, key: str, default: bool) -> bool:
    v = data.get(key, default)
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        return v.strip().lower() not in ("0", "false", "off", "no", "")
    return bool(v)


def _prefs_path() -> str:
    return os.path.join(paths.CACHE_DIR, "update_prefs.json")


def _read_prefs() -> dict:
    """Installer-written preference (the Inno Setup "auto-update" task)."""
    try:
        with open(_prefs_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _write_prefs(auto: bool) -> None:
    try:
        os.makedirs(paths.CACHE_DIR, exist_ok=True)
        tmp = _prefs_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"auto_check": bool(auto)}, f, ensure_ascii=False)
        os.replace(tmp, _prefs_path())
    except Exception:  # noqa: BLE001
        pass


def auto_check_enabled() -> bool:
    """True when the app should check GitHub for updates automatically.

    Precedence: env override -> explicit choice saved by the Install tab switch
    -> the installer's "check for updates automatically" task -> default ON.
    """
    if os.environ.get("VL_AUTO_UPDATE") == "0":
        return False
    data = _read_all()
    if PREF_AUTO_CHECK in data:
        return _get_bool(data, PREF_AUTO_CHECK, DEFAULT_AUTO_CHECK)
    prefs = _read_prefs()
    if "auto_check" in prefs:
        return _get_bool(prefs, "auto_check", DEFAULT_AUTO_CHECK)
    return DEFAULT_AUTO_CHECK


def set_auto_check(enabled: bool) -> None:
    data = _read_all()
    data[PREF_AUTO_CHECK] = bool(enabled)
    _write_all(data)
    _write_prefs(enabled)


def auto_download_enabled() -> bool:
    if os.environ.get("VL_AUTO_DOWNLOAD") == "0":
        return False
    return _get_bool(_read_all(), PREF_AUTO_DOWNLOAD, DEFAULT_AUTO_DOWNLOAD)


def set_auto_download(enabled: bool) -> None:
    data = _read_all()
    data[PREF_AUTO_DOWNLOAD] = bool(enabled)
    _write_all(data)


# --------------------------------------------------------------------------- #
# version helpers
# --------------------------------------------------------------------------- #
def parse_version(value: str) -> tuple:
    """'v1.2.0' -> (1, 2, 0); pre-release suffixes sort before the release."""
    v = str(value or "").strip().lstrip("vV")
    m = re.match(r"^(\d+(?:\.\d+)*)(?:[-+._]?(.*))?$", v)
    if not m:
        return (0,)
    nums = tuple(int(x) for x in m.group(1).split("."))
    suffix = (m.group(2) or "").strip().lower()
    # A release (no suffix) sorts AFTER its pre-releases.
    return nums + ((0, suffix) if suffix else (1, ""))


def is_newer(latest: str, current: str) -> bool:
    try:
        return parse_version(latest) > parse_version(current)
    except Exception:  # noqa: BLE001
        return False


def current_version() -> str:
    return str(getattr(paths, "APP_VERSION", "0.0.0"))


# --------------------------------------------------------------------------- #
# checking
# --------------------------------------------------------------------------- #
def _fetch_json(url: str, timeout: float = 8.0) -> dict:
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read(2 * 1024 * 1024)
    data = json.loads(raw.decode("utf-8", "replace"))
    return data if isinstance(data, dict) else {}


def _cached() -> dict:
    cache = _read_all().get(CACHE_KEY)
    return cache if isinstance(cache, dict) else {}


def cached_update() -> dict:
    """Last cached check result (never hits the network).

    Returns the same shape as :func:`check_for_update` — including ``ok``,
    ``cached=True``, ``checked_at`` and (for a failed check) ``error`` — so the
    Updates card and the shell notice render identically whether the result
    came from the network or from the 24 h cache.
    """
    c = _cached()
    if not c:
        return {}
    info = _normalise(c.get("info") if isinstance(c.get("info"), dict) else c)
    ok = bool(c.get("ok"))
    info.update(ok=ok, error="" if ok else str(c.get("error") or "offline"),
                checked_at=int(c.get("checked_at") or 0), cached=True,
                auto=bool(c.get("auto")))
    return info


def _normalise(api: dict, current: str | None = None) -> dict:
    cur = current or current_version()
    latest = str(api.get("tag_name") or api.get("version") or api.get("latest") or "").strip()
    if latest and not latest.startswith("v") and re.match(r"^\d", latest):
        latest = "v" + latest
    assets = []
    for a in api.get("assets") or []:
        if not isinstance(a, dict) or not a.get("name"):
            continue
        assets.append({
            "name": str(a.get("name")),
            "url": str(a.get("browser_download_url") or a.get("url") or ""),
            "size": int(a.get("size") or 0),
        })
    return {
        "current": cur,
        "latest": latest,
        "has_update": bool(latest) and is_newer(latest, cur),
        "html_url": str(api.get("html_url") or ""),
        "body": str(api.get("body") or ""),
        "published_at": str(api.get("published_at") or ""),
        "assets": assets,
    }


def check_for_update(force: bool = False, timeout: float = 8.0,
                     _fetch=None) -> dict:
    """Check GitHub for a newer release.  Never raises.

    Returns::

        {"ok": bool, "current": "1.2.0", "latest": "v1.3.0", "has_update": bool,
         "html_url": "...", "body": "...", "published_at": "...",
         "assets": [{"name", "url", "size"}], "error": "", "checked_at": int,
         "cached": bool, "auto": bool}
    """
    now = time.time()
    cur = current_version()
    cache = _cached()
    fresh = cache.get("checked_at") and (now - float(cache.get("checked_at") or 0)) < CHECK_INTERVAL_S
    if not force:
        if cache.get("ok") and fresh:
            info = _normalise(cache.get("info") or cache, cur)
            info.update(ok=True, error="", checked_at=int(cache.get("checked_at") or 0),
                        cached=True, auto=bool(cache.get("auto")))
            return info
        if (not cache.get("ok")) and cache.get("checked_at") and \
                (now - float(cache.get("checked_at") or 0)) < RETRY_AFTER_FAIL_S:
            info = _normalise(cache.get("info") or {}, cur)
            info.update(ok=False, error=str(cache.get("error") or "offline"),
                        checked_at=int(cache.get("checked_at") or 0), cached=True,
                        auto=bool(cache.get("auto")))
            return info
    try:
        fetch = _fetch or _fetch_json
        api = fetch(API_URL, timeout)
        if not isinstance(api, dict):
            raise ValueError("unexpected response from the update API")
        info = _normalise(api, cur)
        if not info["latest"]:
            raise ValueError("the release feed has no version tag")
        cache = {"checked_at": now, "ok": True, "auto": bool(cache.get("auto")),
                 "info": info}
        data = _read_all()
        data[CACHE_KEY] = cache
        _write_all(data)
        info.update(ok=True, error="", checked_at=int(now), cached=False,
                    auto=bool(cache.get("auto")))
        return info
    except Exception as exc:  # noqa: BLE001
        msg = _friendly_error(exc)
        data = _read_all()
        prev = cache.get("info") if isinstance(cache.get("info"), dict) else {}
        data[CACHE_KEY] = {"checked_at": now, "ok": False, "auto": bool(cache.get("auto")),
                           "error": msg, "info": prev}
        _write_all(data)
        info = _normalise(prev, cur)
        info.update(ok=False, error=msg, checked_at=int(now), cached=False,
                    auto=bool(cache.get("auto")))
        return info


def _friendly_error(exc: BaseException) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code == 404:
            return "no releases found (HTTP 404)"
        if exc.code in (403, 429):
            return "GitHub API rate limit / access denied (HTTP %s)" % exc.code
        return "GitHub API error (HTTP %s)" % exc.code
    if isinstance(exc, urllib.error.URLError):
        return "network unavailable: %s" % (exc.reason,)
    if isinstance(exc, TimeoutError) or "timed out" in str(exc).lower():
        return "update check timed out"
    if isinstance(exc, ValueError):
        return str(exc)
    return "%s: %s" % (type(exc).__name__, exc)


def should_auto_check() -> bool:
    """True when an automatic check is due (enabled and cache older than 24 h)."""
    if not auto_check_enabled():
        return False
    cache = _cached()
    if not cache:
        return True
    age = time.time() - float(cache.get("checked_at") or 0)
    if cache.get("ok"):
        return age >= CHECK_INTERVAL_S
    return age >= RETRY_AFTER_FAIL_S


def auto_check_startup(force: bool = False) -> dict:
    """Startup helper: run the check only when due (or ``force``).

    Returns the check dict, or ``{}`` when no check was due.
    """
    if not force and not should_auto_check():
        return cached_update() if auto_check_enabled() else {}
    data = _read_all()
    cache = data.get(CACHE_KEY) if isinstance(data.get(CACHE_KEY), dict) else {}
    cache["auto"] = True
    data[CACHE_KEY] = cache
    _write_all(data)
    return check_for_update(force=True)


# --------------------------------------------------------------------------- #
# installer asset selection / download / apply
# --------------------------------------------------------------------------- #
def _arch() -> str:
    m = (os.environ.get("PROCESSOR_ARCHITECTURE") or "").lower()
    if sys.platform == "darwin":
        return "arm64" if (os.uname().machine if hasattr(os, "uname") else "") == "arm64" else "x64"
    if m in ("arm64", "aarch64"):
        return "arm64"
    return "x64"


def installer_asset(info: dict) -> dict | None:
    """Pick the downloadable artifact for this OS/arch from a release info."""
    assets = info.get("assets") or []
    names = {a["name"]: a for a in assets if a.get("name")}
    want: list[str] = []
    if sys.platform.startswith("win"):
        want = [n for n in names if n.lower().endswith(".exe") and "setup" in n.lower()]
        want += [n for n in names if n.lower().endswith(".exe")]
    elif sys.platform == "darwin":
        arch = _arch()
        want = [n for n in names if arch in n and n.lower().endswith((".dmg", ".zip"))]
        want.sort(key=lambda n: 0 if n.lower().endswith(".dmg") else 1)
    else:
        arch = "linux"
        want = [n for n in names if arch in n and n.lower().endswith((".tar.gz", ".deb", ".AppImage"))]
        want.sort(key=lambda n: 0 if n.endswith(".tar.gz") else 1)
    for n in want:
        a = names[n]
        if a.get("url"):
            return a
    return None


def _sha256sums_asset(info: dict) -> dict | None:
    for a in info.get("assets") or []:
        if str(a.get("name", "")).lower() == "sha256sums.txt":
            return a
    return None


def _expected_sha256(info: dict, filename: str, timeout: float = 15.0) -> str:
    """SHA-256 of ``filename`` from the release's SHA256SUMS.txt ('' if absent)."""
    asset = _sha256sums_asset(info)
    if not asset or not asset.get("url"):
        return ""
    try:
        req = urllib.request.Request(asset["url"], headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read(256 * 1024).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return ""
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[-1].lstrip("*") == filename:
            h = parts[0].lower()
            if re.match(r"^[0-9a-f]{64}$", h):
                return h
    return ""


def update_dir() -> str:
    d = os.path.join(paths.CACHE_DIR, "updates")
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        pass
    return d


def download_update(info: dict, progress=None, cancel=None, log=None,
                    timeout: float = 180.0, retries: int = 3) -> dict:
    """Download the installer for ``info`` into ``cache/updates``.

    Verifies size (from the release metadata) and SHA-256 (from the release
    ``SHA256SUMS.txt`` when available).  Never raises; the file is kept on
    success so a Retry after a failed download resumes (``.part``).
    """
    def say(m):
        if log:
            try:
                log(m)
            except Exception:  # noqa: BLE001
                pass

    asset = installer_asset(info)
    if not asset:
        return {"ok": False, "error": "no installer asset for this platform in the release",
                "path": ""}
    name = os.path.basename(asset["name"])
    dest = os.path.join(update_dir(), name)
    expected_sha = _expected_sha256(info, name)
    say("downloading update %s (%s)…" % (name, downloads.human_size(asset.get("size"))))
    try:
        downloads.download(asset["url"], dest, expected_size=asset.get("size") or None,
                           progress=progress, cancel=cancel, timeout=timeout,
                           retries=retries)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "download failed: %s" % (exc,), "path": ""}
    if expected_sha:
        # Report the verification phase explicitly (0 of <size>) so the Updates
        # card can show a determinate "Verifying · N%" bar instead of jumping
        # from 100 % straight to "starting the installer".
        try:
            vsize = os.path.getsize(dest)
            if progress:
                try:
                    progress(0, vsize)
                except Exception:  # noqa: BLE001
                    pass
            got = downloads.sha256_file(dest, progress=progress)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": "sha256 failed: %s" % (exc,), "path": dest}
        if got.lower() != expected_sha.lower():
            try:
                os.remove(dest)
            except OSError:
                pass
            return {"ok": False,
                    "error": "SHA-256 mismatch — the downloaded update was removed",
                    "path": ""}
        say("update verified (SHA-256 ok)")
    else:
        say("update downloaded (no SHA256SUMS.txt asset to verify against)")
    return {"ok": True, "error": "", "path": dest, "name": name,
            "sha256": expected_sha, "version": info.get("latest", "")}


def apply_update(installer_path: str) -> dict:
    """Start the downloaded installer (Windows) / open the release page.

    On Windows the Inno Setup installer runs silently with a progress window
    (``/SILENT``), keeps user data (voices/accounts/models in the app dir are
    preserved — only app files are replaced) and does NOT restart the PC.
    The caller should close the application right after calling this.
    """
    path = os.path.abspath(installer_path or "")
    if not os.path.isfile(path):
        return {"ok": False, "error": "installer file not found: %s" % path}
    if sys.platform.startswith("win"):
        try:
            # Keep the user's auto-update choice: the installer preserves an
            # existing cache/update_prefs.json on a silent update, and gets the
            # right task value when the file does not exist yet.
            tasks = "desktopicon,startmenuicon"
            try:
                if auto_check_enabled():
                    tasks += ",autoupdate"
            except Exception:  # noqa: BLE001
                tasks += ",autoupdate"
            subprocess.Popen(
                [path, "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/TASKS=" + tasks],
                close_fds=True,
            )
            return {"ok": True, "error": "", "launched": path}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": "could not start the installer: %s" % (exc,)}
    return {"ok": False, "error": "automatic install is supported on Windows only; "
                                  "download the new release from the release page",
            "release_page": RELEASES_PAGE}


def release_page(info: dict | None = None) -> str:
    info = info or {}
    return str(info.get("html_url") or (RELEASES_PAGE + "/latest"))


def clear_cache() -> None:
    # drop= so the merge-on-write below cannot restore a stale cache key.
    _write_all({}, drop=(CACHE_KEY,))


__all__ = [
    "REPO", "RELEASES_PAGE", "API_URL", "CHECK_INTERVAL_S",
    "auto_check_enabled", "set_auto_check", "auto_download_enabled",
    "set_auto_download", "should_auto_check", "check_for_update",
    "auto_check_startup", "cached_update", "installer_asset",
    "download_update", "apply_update", "release_page", "current_version",
    "parse_version", "is_newer", "update_dir", "clear_cache",
]
