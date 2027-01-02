# -*- coding: utf-8 -*-
"""Download manager for VirtualLive (install tab).

Stdlib only so it works with the bundled runtime and with a plain Python.
Supports: resumable ``.part`` downloads, progress callbacks, cancellation,
size / SHA-256 verification, retries and safe ZIP extraction.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from typing import Callable, Optional

USER_AGENT = "VirtualLive/1.0 (https://github.com/AkitaFI/VirtualLive)"
CHUNK = 1 << 18  # 256 KB
# progress callback throttling (seconds between UI updates)
_EMIT_INTERVAL = 0.08
_EMIT_LAST: dict[int, float] = {}

ProgressCb = Optional[Callable[[int, Optional[int]], None]]
CancelCb = Optional[Callable[[], bool]]


class DownloadError(Exception):
    """Raised when a download or extraction fails."""


class DownloadCancelled(DownloadError):
    """Raised when the user cancels."""


def human_size(n) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "?"
    if n < 1024:
        return "%d Б" % int(n)
    for unit in ("КБ", "МБ", "ГБ"):
        n /= 1024.0
        if n < 1024.0 or unit == "ГБ":
            return ("%.1f %s" % (n, unit)).replace(".0 ", " ")
    return "%.1f ГБ" % n


def _cancelled(cancel: CancelCb) -> bool:
    try:
        return bool(cancel and cancel())
    except Exception:  # noqa: BLE001
        return False


def _emit(progress: ProgressCb, done: int, total: Optional[int],
          force: bool = False) -> None:
    """Invoke *progress*, throttled to ~12 updates/s so the UI thread is not flooded.

    The first update and any update after a pause always go through; ``force``
    bypasses the throttle for phase transitions (e.g. "download finished, SHA-256
    verification starts at 0 of <size>").  The final state is reported by the
    install tab when the task finishes.
    """
    if progress is None:
        return
    now = time.monotonic()
    key = id(progress)
    last = _EMIT_LAST.get(key, 0.0)
    if not force and now - last < _EMIT_INTERVAL:
        return
    _EMIT_LAST[key] = now
    if len(_EMIT_LAST) > 256:  # prune stale entries from previous downloads
        for k in list(_EMIT_LAST)[:-64]:
            _EMIT_LAST.pop(k, None)
    try:
        progress(done, total)
    except Exception:  # noqa: BLE001
        pass


def sha256_file(path: str, progress: ProgressCb = None, cancel: CancelCb = None,
                total: Optional[int] = None) -> str:
    """SHA-256 of a file, reading in chunks (cancellable)."""
    h = hashlib.sha256()
    size = total if total is not None else os.path.getsize(path)
    done = 0
    with open(path, "rb") as f:
        while True:
            if _cancelled(cancel):
                raise DownloadCancelled("отменено")
            buf = f.read(1 << 20)
            if not buf:
                break
            h.update(buf)
            done += len(buf)
            _emit(progress, done, size)
    return h.hexdigest()


def same_file(path: str, expected_size: Optional[int] = None,
              expected_sha256: Optional[str] = None) -> bool:
    """True when *path* exists, has the expected size and (optionally) hash."""
    try:
        if not os.path.isfile(path):
            return False
        if expected_size and os.path.getsize(path) != int(expected_size):
            return False
        if expected_sha256:
            return sha256_file(path).lower() == expected_sha256.lower()
        return True
    except Exception:  # noqa: BLE001
        return False


def _parse_content_range(value: str) -> tuple[int, int, int]:
    """'bytes 100-199/1000' -> (100, 199, 1000); total may be -1."""
    try:
        unit, rest = value.split(" ", 1)
        if unit.strip().lower() != "bytes":
            return 0, 0, -1
        rng, total = rest.split("/", 1)
        start, end = rng.split("-", 1)
        return int(start), int(end), int(total)
    except Exception:  # noqa: BLE001
        return 0, 0, -1


def _attempt(url: str, part: str, dest: str, expected_size: Optional[int],
             expected_sha256: Optional[str], progress: ProgressCb,
             cancel: CancelCb, timeout: float) -> str:
    have = os.path.getsize(part) if os.path.isfile(part) else 0
    if expected_size and have > int(expected_size):
        try:
            os.remove(part)
        except OSError:
            pass
        have = 0

    headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if have > 0:
        headers["Range"] = "bytes=%d-" % have
    req = urllib.request.Request(url, headers=headers)
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        if exc.code == 416 and have > 0:
            # The .part is already complete or invalid; drop it and retry fresh.
            try:
                os.remove(part)
            except OSError:
                pass
            raise DownloadError("HTTP 416 (повтор с нуля)") from None
        raise DownloadError("HTTP %s: %s" % (exc.code, url)) from None
    except urllib.error.URLError as exc:
        raise DownloadError("сеть недоступна: %s" % (exc.reason,)) from None

    with resp:
        status = getattr(resp, "status", 200) or 200
        total: Optional[int] = expected_size
        append = have > 0 and status == 206
        if status == 206:
            _start, _end, rng_total = _parse_content_range(resp.headers.get("Content-Range", ""))
            if rng_total > 0:
                total = rng_total
        else:
            # Server ignored Range (or fresh download): start over.
            append = False
            have = 0
        clen = resp.headers.get("Content-Length")
        if total is None and clen and clen.isdigit():
            total = int(clen) + have

        mode = "ab" if append else "wb"
        done = have
        _emit(progress, done, total)
        with open(part, mode) as f:
            while True:
                if _cancelled(cancel):
                    raise DownloadCancelled("отменено")
                try:
                    buf = resp.read(CHUNK)
                except Exception as exc:  # noqa: BLE001
                    raise DownloadError("обрыв соединения: %s" % (exc,)) from None
                if not buf:
                    break
                f.write(buf)
                done += len(buf)
                _emit(progress, done, total)

    # The download body is complete: make sure the UI sees 100 % before the
    # (possibly long) SHA-256 verification phase starts.
    _emit(progress, done, total, force=True)
    size = os.path.getsize(part)
    if expected_size and size != int(expected_size):
        raise DownloadError("размер не совпал: получено %d из %d байт" % (size, int(expected_size)))
    if expected_sha256:
        # Verification phase: report 0 of <size> (not 0 of unknown) so the UI can
        # show a determinate "Verifying · N%" bar from the first instant.
        _emit(progress, 0, size, force=True)
        got = sha256_file(part, progress, cancel, total=size)
        if got.lower() != expected_sha256.lower():
            try:
                os.remove(part)
            except OSError:
                pass
            raise DownloadError("контрольная сумма не совпала (файл повреждён)")
    os.replace(part, dest)
    return dest


def download(url: str, dest: str, *, expected_size: Optional[int] = None,
             expected_sha256: Optional[str] = None, progress: ProgressCb = None,
             cancel: CancelCb = None, timeout: float = 60.0, retries: int = 3) -> str:
    """Download *url* to *dest* (resumable, verified, cancellable)."""
    dest = os.path.abspath(dest)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    # Only http(s): urllib would otherwise accept file:// (local file read via a
    # pasted "URL") or ftp://.  Catalog URLs and the release CDN are https.
    try:
        _scheme = urllib.parse.urlparse(str(url)).scheme.lower()
    except Exception:  # noqa: BLE001
        _scheme = ""
    if _scheme not in ("http", "https"):
        raise DownloadError("неподдерживаемая ссылка (нужен http/https): %s" % url)
    if same_file(dest, expected_size, expected_sha256):
        _emit(progress, expected_size or os.path.getsize(dest), expected_size)
        return dest
    part = dest + ".part"
    last: Exception | None = None
    for attempt in range(1, int(retries) + 1):
        if _cancelled(cancel):
            raise DownloadCancelled("отменено")
        try:
            return _attempt(url, part, dest, expected_size, expected_sha256,
                            progress, cancel, timeout)
        except DownloadCancelled:
            raise
        except DownloadError as exc:
            last = exc
            if _cancelled(cancel):
                raise DownloadCancelled("отменено") from None
            if attempt < retries:
                time.sleep(min(2.0 * attempt, 6.0))
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt < retries:
                time.sleep(min(2.0 * attempt, 6.0))
    raise DownloadError("не удалось скачать %s: %s" % (os.path.basename(dest), last))


def safe_extract_zip(zip_path: str, dest_dir: str, progress: ProgressCb = None,
                     cancel: CancelCb = None) -> None:
    """Extract a ZIP into *dest_dir*, refusing path traversal and absolute paths."""
    dest_dir = os.path.abspath(dest_dir)
    os.makedirs(dest_dir, exist_ok=True)
    with zipfile.ZipFile(zip_path) as zf:
        bad = zf.testzip()
        if bad:
            raise DownloadError("архив повреждён: %s" % bad)
        infos = zf.infolist()
        total = sum(i.file_size for i in infos)
        done = 0
        for info in infos:
            if _cancelled(cancel):
                raise DownloadCancelled("отменено")
            name = info.filename
            target = os.path.abspath(os.path.join(dest_dir, name))
            if not (target == dest_dir or target.startswith(dest_dir + os.sep)):
                raise DownloadError("небезопасный путь в архиве: %s" % name)
            if info.is_dir():
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as out:
                while True:
                    if _cancelled(cancel):
                        raise DownloadCancelled("отменено")
                    buf = src.read(1 << 20)
                    if not buf:
                        break
                    out.write(buf)
                    done += len(buf)
                    _emit(progress, done, total)


def find_files(root: str, names) -> dict:
    """Find files by basename anywhere under *root* (shallow first)."""
    want = set(names)
    out: dict = {}
    if not os.path.isdir(root):
        return out
    for dirpath, _dirs, files in os.walk(root):
        for fn in files:
            if fn in want and fn not in out:
                out[fn] = os.path.join(dirpath, fn)
        if len(out) >= len(want):
            break
    return out


def copy_replace(src: str, dst: str) -> None:
    """Atomic-ish copy (copy to .tmp next to dst, then replace)."""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = dst + ".tmp"
    shutil.copyfile(src, tmp)
    os.replace(tmp, dst)


__all__ = [
    "DownloadError", "DownloadCancelled", "human_size", "sha256_file", "same_file",
    "download", "safe_extract_zip", "find_files", "copy_replace", "USER_AGENT",
]
