# -*- coding: utf-8 -*-
"""Restricted read-only file server for the PC -> Colab reverse tunnel.

The runtime (Colab VM) pulls a *small, fixed set* of files from this PC over the
reverse SSH tunnel (127.0.0.1:19000): RVC server scripts, the template
``voices.json`` registry, base models, voice packs, the DLC bundle, training
datasets/checkpoints and face-swap models.  It never needs OAuth tokens, account
profiles, keyrings, logs or arbitrary files.

The previous implementation was ``python -m http.server --directory <app>``:
the whole VirtualLive directory (including ``voice/accounts/*`` with OAuth
tokens in plaintext keyring files and emails, and ``faceswap/models/*``) was
served to every local process and to anything forwarded through the tunnel.
This module serves only an allowlisted set of path patterns and refuses
everything else with 404.  It is a drop-in replacement for the static server
started by ``colab_runtime.ensure_file_servers``.

Run:
    python pc_file_server.py --port 19000 [--root <app root>]
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import posixpath
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_ROOT = os.path.dirname(HERE)

# ---------------------------------------------------------------------------
# Allowlist: only these paths (relative to the app root, forward slashes) are
# ever served.  Everything else -> 404 (never listed, never hinted).
# ---------------------------------------------------------------------------
ALLOWED_EXACT = {
    "voice/voices/voices.json",
    "LICENSE",
    "NOTICE.md",
    "THIRD_PARTY.md",
}

ALLOWED_GLOBS = (
    # RVC server + runtime scripts pushed/pulled over the tunnel
    "voice/server_streaming.py",
    "voice/rvc_onnx.py",
    "voice/colab_bootstrap.py",
    "voice/fs_bootstrap.py",
    "voice/local_rvc_up.py",
    "voice/voices.py",
    "voice/device_util.py",
    "voice/rvc_upload_server.py",
    "voice/client_rvc.py",
    # training runner scripts
    "voice/train/*.py",
    # voice library: only the five voice files per voice id
    "voice/voices/*/voice.onnx",
    "voice/voices/*/index.npy",
    "voice/voices/*/rvc.json",
    "voice/voices/*/meta.json",
    "voice/voices/*/reference.wav",
    # base models (shared across voices)
    "cloud-pack/voice/contentvec.onnx",
    "cloud-pack/voice/rmvpe.onnx",
    "cloud-pack/voice/mel_basis.npy",
    # face-swap runtime scripts + bundle + models
    "faceswap/fs_service.py",
    "faceswap/dlc_look.py",
    "faceswap/blending.py",
    "faceswap/dlc_bridge.py",
    "faceswap/colab_worker.py",
    "faceswap/dlc_bundle.zip",
    "faceswap/.dlc_bundle.stamp",
    "faceswap/models/inswapper_128.onnx",
    "faceswap/models/gfpgan-1024.onnx",
    "faceswap/models/buffalo_l.zip",
    "faceswap/models/buffalo_l/*.onnx",
    # training datasets/checkpoints (only inside voice/train_jobs/<job>)
    "voice/train_jobs/*/dataset_manifest.json",
    "voice/train_jobs/*/dataset/*.wav",
    "voice/train_jobs/*/dataset/*.flac",
    "voice/train_jobs/*/dataset/*.npy",
    "voice/train_jobs/*/dataset/*.json",
    "voice/train_jobs/*/ckpt/*",
    # legacy optional voice pack (only when the user placed it at the root)
    "RVC-Voice-Cloud-Pack.zip",
)


def is_allowed(rel: str) -> bool:
    """True when ``rel`` (forward-slash path relative to root) may be served."""
    rel = str(rel or "").replace("\\", "/").lstrip("/")
    if not rel or rel.endswith("/"):
        return False
    # reject empty / dot / traversal segments before matching
    parts = rel.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return False
    if any(p.startswith(".") and p not in (".dlc_bundle.stamp",) for p in parts):
        return False
    # never serve anything under the secrets/config plants
    low = rel.lower()
    if low.startswith(("voice/accounts/", "voice/winaccounts/", "runtime/", "dist/",
                       "logs/", "cache/", ".git/", "_vl_build/")):
        return False
    if rel in ALLOWED_EXACT:
        return True
    return any(fnmatch.fnmatchcase(rel, pat) for pat in ALLOWED_GLOBS)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "VLFileServer/1.0"

    def log_message(self, fmt, *args):
        # quiet: only log refusals and errors (not every request)
        pass

    def _root(self) -> str:
        return getattr(self.server, "vl_root", DEFAULT_ROOT)

    def _json(self, obj, code=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _resolve(self, url_path: str) -> str | None:
        """Map a URL path to an allowed absolute file path, or None."""
        raw = urllib.parse.unquote(url_path.split("?", 1)[0])
        raw = raw.replace("\\", "/")
        norm = posixpath.normpath(raw)
        rel = norm.lstrip("/")
        if ".." in raw.split("/") or norm.startswith("../") or norm == "..":
            return None
        if not is_allowed(rel):
            return None
        root = os.path.abspath(self._root())
        full = os.path.abspath(os.path.join(root, *rel.split("/")))
        if not full.startswith(root + os.sep):
            return None
        # reject symlink escapes: the final real path must stay inside root and
        # the requested relative path must still be allowlisted.
        try:
            real = os.path.realpath(full)
            real_root = os.path.realpath(root)
            if not (real == real_root or real.startswith(real_root + os.sep)):
                return None
            real_rel = os.path.relpath(real, real_root).replace(os.sep, "/")
            if not is_allowed(real_rel):
                return None
        except OSError:
            return None
        return full

    def do_GET(self):  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path == "/health":
            self._json({"ok": True, "service": "vl-file-server",
                        "root": self._root(), "restricted": True})
            return
        if path == "/list":
            self._json({"ok": False, "error": "listing is disabled (restricted server)"}, 403)
            return
        full = self._resolve(path)
        if full is None:
            # Do not reveal whether the file exists or was merely disallowed.
            self._json({"ok": False, "error": "not found"}, 404)
            return
        try:
            st = os.stat(full)
            if not os.path.isfile(full):
                raise FileNotFoundError(full)
        except OSError:
            self._json({"ok": False, "error": "not found"}, 404)
            return
        size = st.st_size
        # Single-range support (download tools resume with Range).
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        partial = False
        if rng and rng.startswith("bytes="):
            try:
                spec = rng[len("bytes="):].split(",")[0].strip()
                s, e = spec.split("-", 1)
                if s == "":
                    start = max(0, size - int(e))
                else:
                    start = int(s)
                    end = int(e) if e else size - 1
                end = min(end, size - 1)
                if start < 0 or start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", "bytes */%d" % size)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                partial = True
            except Exception:  # noqa: BLE001
                start, end, partial = 0, size - 1, False
        length = end - start + 1
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-store")
        if partial:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()
        try:
            with open(full, "rb") as f:
                if start:
                    f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(1 << 20, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_HEAD(self):  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/health":
            self._json({"ok": True, "service": "vl-file-server", "restricted": True})
            return
        full = self._resolve(parsed.path)
        if full is None or not os.path.isfile(full):
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        size = os.path.getsize(full)
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()

    def do_POST(self):  # noqa: N802
        self._json({"ok": False, "error": "read-only"}, 405)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Restricted VirtualLive PC file server (Colab tunnel)")
    ap.add_argument("--host", default="127.0.0.1", help="bind address (keep 127.0.0.1)")
    ap.add_argument("--port", type=int, default=int(os.environ.get("RVC_HTTP_PORT", "19000")))
    ap.add_argument("--root", default=os.environ.get("VL_FILE_SERVER_ROOT", DEFAULT_ROOT))
    args = ap.parse_args(argv)
    root = os.path.abspath(args.root)
    if not os.path.isdir(root):
        print("root not found: %s" % root, file=sys.stderr)
        return 2
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.vl_root = root
    httpd.daemon_threads = True
    print("[vl-file-server] restricted server on http://%s:%d (root=%s)" % (args.host, args.port, root), flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
