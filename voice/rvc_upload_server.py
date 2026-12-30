# -*- coding: utf-8 -*-
"""Tiny upload receiver for the RVC voice pipeline (runs in WSL, 127.0.0.1:19002).

  GET  /health
       -> {"ok":true,"dir":...,"uploads":N,"bytes":...}

  POST /upload?name=<safe>.zip
       body  : raw bytes of the file (Content-Length required, up to 2 GiB)
       write : atomically to <incoming-dir>/<safe>.zip (stream -> .part -> rename)
       reply : {"ok":true,"path":...,"size":...}
       errors: 400 bad name / missing length, 413 too large, 409 busy name conflict

  GET  /list
       -> {"ok":true,"files":[{"name","size","mtime"}]}

Only stdlib is used, so it runs on the WSL Python without venv setup.
Filename is restricted to [A-Za-z0-9_.-] and must end with ".zip".

Run:
  python3 rvc_upload_server.py --port 19002 --dir /mnt/c/.../rvc-cloud/voices_incoming
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

_HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DIR = os.path.join(_HERE, "voices_incoming")
MAX_BYTES = 2 * 1024 * 1024 * 1024          # 2 GiB
CHUNK = 1024 * 1024
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,120}$")

STATE = {"dir": DEFAULT_DIR, "uploads": 0, "bytes": 0, "busy": set(), "busy_lock": threading.Lock(), "lock": threading.Lock()}


def safe_name(raw: str) -> str:
    name = (raw or "").strip()
    if not name or not NAME_RE.match(name):
        raise ValueError("bad name: only [A-Za-z0-9_.-]{1,120} allowed")
    if name.startswith(".") or ".." in name:
        raise ValueError("bad name: dot names are not allowed")
    if not name.lower().endswith(".zip"):
        raise ValueError("bad name: must end with .zip")
    return name


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "RVCUpload/1.0"

    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/health":
            self._json({"ok": True, "dir": STATE["dir"], "uploads": STATE["uploads"], "bytes": STATE["bytes"]})
            return
        if path == "/list":
            files = []
            try:
                for n in sorted(os.listdir(STATE["dir"])):
                    p = os.path.join(STATE["dir"], n)
                    if os.path.isfile(p) and not n.endswith(".part"):
                        st = os.stat(p)
                        files.append({"name": n, "size": st.st_size, "mtime": int(st.st_mtime)})
            except FileNotFoundError:
                pass
            self._json({"ok": True, "files": files})
            return
        self._json({"ok": False, "error": "not found", "path": path}, 404)

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path != "/upload":
            self._json({"ok": False, "error": "not found", "path": parsed.path}, 404)
            return
        try:
            query = parse_qs(parsed.query)
            raw_name = query.get("name", [""])[0]
            try:
                name = safe_name(raw_name)
            except ValueError as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
                return
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                self._json({"ok": False, "error": "Content-Length header required"}, 411)
                return
            if length <= 0:
                self._json({"ok": False, "error": "empty body"}, 400)
                return
            if length > MAX_BYTES:
                self._json({"ok": False, "error": "file too large (max %d bytes)" % MAX_BYTES}, 413)
                return

            os.makedirs(STATE["dir"], exist_ok=True)
            with STATE["busy_lock"]:
                if name in STATE["busy"]:
                    self._json({"ok": False, "error": "upload already in progress for %s" % name}, 409)
                    return
                STATE["busy"].add(name)
            dst = os.path.join(STATE["dir"], name)
            tmp = dst + ".part.%d" % os.getpid()
            t0 = time.time()
            got = 0
            try:
                with open(tmp, "wb") as f:
                    remaining = length
                    while remaining > 0:
                        chunk = self.rfile.read(min(CHUNK, remaining))
                        if not chunk:
                            raise IOError("client closed after %d of %d bytes" % (got, length))
                        f.write(chunk)
                        got += len(chunk)
                        remaining -= len(chunk)
                    f.flush()
                    os.fsync(f.fileno())
                if got != length:
                    raise IOError("short upload: %d != %d" % (got, length))
                os.replace(tmp, dst)
            except Exception:
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except OSError:
                    pass
                raise
            finally:
                with STATE["busy_lock"]:
                    STATE["busy"].discard(name)
            with STATE["lock"]:
                STATE["uploads"] += 1
                STATE["bytes"] += got
            print("[upload] %s <- %d bytes in %.1fs" % (dst, got, time.time() - t0), flush=True)
            self._json({"ok": True, "path": dst, "size": got, "name": name})
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._json({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}, 500)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="RVC upload receiver (HTTP, raw body)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=int(os.environ.get("RVC_UPLOAD_PORT", "19002")))
    ap.add_argument("--dir", default=os.environ.get("RVC_INCOMING_DIR", DEFAULT_DIR))
    args = ap.parse_args(argv)
    STATE["dir"] = os.path.abspath(args.dir)
    os.makedirs(STATE["dir"], exist_ok=True)
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.daemon_threads = True
    print("[upload] listening on http://%s:%d -> %s" % (args.host, args.port, STATE["dir"]), flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
