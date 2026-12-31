# -*- coding: utf-8 -*-
"""Tiny upload receiver for the RVC voice pipeline (runs on the PC, 127.0.0.1:19002).

  GET  /health
       -> {"ok":true,"dir":...,"jobs_dir":...,"uploads":N,"bytes":...}

  POST /upload?name=<safe>.zip
       body  : raw bytes of the file (Content-Length required, up to 2 GiB)
       write : atomically to <incoming-dir>/<safe>.zip (stream -> .part -> rename)
       reply : {"ok":true,"path":...,"size":...}
       errors: 400 bad name / missing length, 413 too large, 409 busy name conflict

  GET  /list
       -> {"ok":true,"files":[{"name","size","mtime"}]}

  Training checkpoint persistence (cross-machine resume):
  POST /train_ckpt?job_id=<safe>&name=<safe>
       body  : raw bytes of a checkpoint / run file (G_*.pth, D_*.pth, config.json,
               model_info.json, training_data.json, progress note; up to 4 GiB)
       write : atomically to <jobs-dir>/<job_id>/ckpt/<name> (stream -> .part -> rename)
       reply : {"ok":true,"path":...,"size":...,"name":...}
  GET  /train_ckpt?job_id=<safe>
       -> {"ok":true,"job_id":...,"dir":...,"files":[{"name","size","mtime"}]}
  GET  /train_ckpt?job_id=<safe>&name=<safe>
       -> raw bytes of a stored checkpoint file (fallback when the static server
          on 19000 is not reachable; the runner normally pulls from 19000)

  The static file server on 19000 is rooted at the app root, so the same files are
  also readable at http://127.0.0.1:19000/voice/train_jobs/<job_id>/ckpt/<name>
  (a new Colab VM pulls them through the reverse SSH tunnel).

Only stdlib is used, so it runs on the bundled Python without venv setup.
File names are restricted to [A-Za-z0-9_.-] and may not start with a dot.

Run:
  python rvc_upload_server.py --port 19002 --dir <voice>/voices_incoming --jobs-dir <voice>/train_jobs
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
DEFAULT_JOBS_DIR = os.environ.get("RVC_TRAIN_JOBS") or os.path.join(_HERE, "train_jobs")
MAX_BYTES = 2 * 1024 * 1024 * 1024          # 2 GiB (voice.zip)
MAX_CKPT_BYTES = 4 * 1024 * 1024 * 1024     # 4 GiB per checkpoint file (G_/D_ with optimizer state)
CHUNK = 1024 * 1024
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,120}$")

STATE = {
    "dir": DEFAULT_DIR,
    "jobs_dir": DEFAULT_JOBS_DIR,
    "uploads": 0,
    "bytes": 0,
    "ckpt_uploads": 0,
    "ckpt_bytes": 0,
    "busy": set(),
    "busy_lock": threading.Lock(),
    "lock": threading.Lock(),
}


def safe_name(raw: str) -> str:
    name = (raw or "").strip()
    if not name or not NAME_RE.match(name):
        raise ValueError("bad name: only [A-Za-z0-9_.-]{1,120} allowed")
    if name.startswith(".") or ".." in name:
        raise ValueError("bad name: dot names are not allowed")
    if not name.lower().endswith(".zip"):
        raise ValueError("bad name: must end with .zip")
    return name


def safe_job_id(raw: str) -> str:
    job = (raw or "").strip()
    if not job or not NAME_RE.match(job):
        raise ValueError("bad job_id: only [A-Za-z0-9_.-]{1,120} allowed")
    if job.startswith(".") or ".." in job:
        raise ValueError("bad job_id: dot names are not allowed")
    return job


def safe_ckpt_name(raw: str) -> str:
    name = (raw or "").strip()
    if not name or not NAME_RE.match(name):
        raise ValueError("bad checkpoint name: only [A-Za-z0-9_.-]{1,120} allowed")
    if name.startswith(".") or ".." in name:
        raise ValueError("bad checkpoint name: dot names are not allowed")
    if name.lower().endswith(".part") or ".part." in name.lower():
        raise ValueError("bad checkpoint name: partial upload names are not allowed")
    return name


def ckpt_path(job_id: str, name: str) -> str:
    return os.path.join(STATE["jobs_dir"], safe_job_id(job_id), "ckpt", safe_ckpt_name(name))


def ckpt_dir(job_id: str) -> str:
    return os.path.join(STATE["jobs_dir"], safe_job_id(job_id), "ckpt")


def _dir_writable(d: str) -> bool:
    """True when this process can create files in d (probes with a temp file)."""
    try:
        os.makedirs(d, exist_ok=True)
        probe = os.path.join(d, ".write_probe.%d" % os.getpid())
        with open(probe, "wb") as f:
            f.write(b"x")
        os.remove(probe)
        return True
    except OSError:
        return False


def ckpt_dir_for_write(job_id: str) -> tuple[str, str]:
    """(absolute dir, rel dir) to store checkpoints for a job.

    The normal location is <jobs>/<job>/ckpt.  If that directory exists but is
    not writable by this process (e.g. it was created by a different Windows
    integrity level / ACL), a fresh sibling <job>/ckpt_new is used instead;
    the runner discovers the actual directory through GET /train_ckpt (the
    `rel` field is the static-server path).  An existing ckpt dir that IS
    writable is always preferred, so normal operation is unchanged.
    """
    job = safe_job_id(job_id)
    base = os.path.join(STATE["jobs_dir"], job)
    cached = STATE.setdefault("ckpt_dirs", {}).get(job)
    if cached:
        d, rel = cached
        if os.path.isdir(d):
            return d, rel
    normal = os.path.join(base, "ckpt")
    if _dir_writable(normal):
        rel = "voice/train_jobs/%s/ckpt" % job
        STATE["ckpt_dirs"][job] = (normal, rel)
        return normal, rel
    alt = os.path.join(base, "ckpt_new")
    if _dir_writable(alt):
        rel = "voice/train_jobs/%s/ckpt_new" % job
        STATE["ckpt_dirs"][job] = (alt, rel)
        return alt, rel
    # last resort: report the normal path so the error names it
    return normal, "voice/train_jobs/%s/ckpt" % job


def ckpt_dir_for_read(job_id: str) -> tuple[str, str]:
    """(absolute dir, rel dir) where a job's checkpoints currently live."""
    job = safe_job_id(job_id)
    cached = STATE.setdefault("ckpt_dirs", {}).get(job)
    if cached and os.path.isdir(cached[0]):
        return cached
    for name in ("ckpt", "ckpt_new"):
        d = os.path.join(STATE["jobs_dir"], job, name)
        if os.path.isdir(d) and os.listdir(d):
            rel = "voice/train_jobs/%s/%s" % (job, name)
            STATE["ckpt_dirs"][job] = (d, rel)
            return d, rel
    return ckpt_dir(job), "voice/train_jobs/%s/ckpt" % job


def prune_ckpt_dir(job_id: str) -> list[str]:
    """Keep only the generation named by manifest.json after each manifest upload.

    The runner uploads each generation under generation-specific names
    (gen<epoch>_<step>__G.pth / __D.pth / __w.pth), big files first and
    manifest.json LAST, so the manifest never points at a half-stored
    generation.  Once a new manifest is stored the previous generation is
    obsolete (a resume takes the manifest's generation), so old generations and
    legacy canonical files (G_2333333.pth / D_2333333.pth / old weights) are
    removed to bound disk use (~1.3 GB per job instead of ~26 GB).
    """
    d = ckpt_dir(job_id)
    try:
        man = json.load(open(os.path.join(d, "manifest.json"), encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return []
    files = man.get("files") if isinstance(man, dict) else None
    if not isinstance(files, list):
        return []
    names = {str(e.get("name")) for e in files if isinstance(e, dict) and e.get("name")}
    kinds = {str(e.get("kind")) for e in files if isinstance(e, dict)}
    if not {"G", "D"} <= kinds:
        return []  # incomplete manifest: never prune against it
    keep = {"manifest.json", "epoch.txt", "config.json", "model_info.json",
            "training_data.json", "standard_owner.json"} | names
    removed = []
    try:
        for n in os.listdir(d):
            if n in keep or n.endswith(".part") or n.startswith("."):
                continue
            p = os.path.join(d, n)
            if os.path.isfile(p):
                try:
                    os.remove(p)
                    removed.append(n)
                except OSError:
                    pass
    except OSError:
        pass
    if removed:
        print("[ckpt] pruned old files in %s: %s" % (d, ", ".join(removed)), flush=True)
    return removed


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "RVCUpload/1.1"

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

    def _send_file(self, path: str):
        try:
            size = os.path.getsize(path)
            f = open(path, "rb")
        except OSError:
            self._json({"ok": False, "error": "not found"}, 404)
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.end_headers()
            while True:
                block = f.read(CHUNK)
                if not block:
                    break
                self.wfile.write(block)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            f.close()

    def _list_ckpt(self, job_id: str):
        d = ckpt_dir(job_id)
        files = []
        try:
            for n in sorted(os.listdir(d)):
                if n.endswith(".part") or n.startswith("."):
                    continue
                p = os.path.join(d, n)
                if os.path.isfile(p):
                    st = os.stat(p)
                    files.append({"name": n, "size": st.st_size, "mtime": int(st.st_mtime)})
        except FileNotFoundError:
            pass
        self._json({"ok": True, "job_id": job_id, "dir": d, "files": files})

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/health":
            self._json({"ok": True, "dir": STATE["dir"], "jobs_dir": STATE["jobs_dir"],
                        "uploads": STATE["uploads"], "bytes": STATE["bytes"],
                        "ckpt_uploads": STATE["ckpt_uploads"], "ckpt_bytes": STATE["ckpt_bytes"]})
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
        if path == "/train_ckpt":
            try:
                query = parse_qs(parsed.query)
                job_id = safe_job_id(query.get("job_id", [""])[0])
                raw_name = query.get("name", [""])[0]
            except ValueError as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
                return
            if raw_name:
                try:
                    p = ckpt_path(job_id, raw_name)
                except ValueError as exc:
                    self._json({"ok": False, "error": str(exc)}, 400)
                    return
                self._send_file(p)
                return
            self._list_ckpt(job_id)
            return
        self._json({"ok": False, "error": "not found", "path": path}, 404)

    def _receive(self, dst: str, key: str, max_bytes: int) -> int:
        """Stream the request body into dst atomically; returns bytes written."""
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            raise ValueError("Content-Length header required")
        if length <= 0:
            raise ValueError("empty body")
        if length > max_bytes:
            raise OverflowError("file too large (max %d bytes)" % max_bytes)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with STATE["busy_lock"]:
            if key in STATE["busy"]:
                raise FileExistsError("upload already in progress for %s" % key)
            STATE["busy"].add(key)
        tmp = dst + ".part.%d" % os.getpid()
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
                STATE["busy"].discard(key)
        return got

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path not in ("/upload", "/train_ckpt"):
            self._json({"ok": False, "error": "not found", "path": parsed.path}, 404)
            return
        t0 = time.time()
        try:
            query = parse_qs(parsed.query)
            if parsed.path == "/upload":
                raw_name = query.get("name", [""])[0]
                try:
                    name = safe_name(raw_name)
                except ValueError as exc:
                    self._json({"ok": False, "error": str(exc)}, 400)
                    return
                dst = os.path.join(STATE["dir"], name)
                key = "zip:" + name
                try:
                    got = self._receive(dst, key, MAX_BYTES)
                except ValueError as exc:
                    self._json({"ok": False, "error": str(exc)}, 411 if "Content-Length" in str(exc) else 400)
                    return
                except OverflowError as exc:
                    self._json({"ok": False, "error": str(exc)}, 413)
                    return
                except FileExistsError as exc:
                    self._json({"ok": False, "error": str(exc)}, 409)
                    return
                with STATE["lock"]:
                    STATE["uploads"] += 1
                    STATE["bytes"] += got
                print("[upload] %s <- %d bytes in %.1fs" % (dst, got, time.time() - t0), flush=True)
                self._json({"ok": True, "path": dst, "size": got, "name": name})
                return
            # /train_ckpt
            try:
                job_id = safe_job_id(query.get("job_id", [""])[0])
                name = safe_ckpt_name(query.get("name", [""])[0])
            except ValueError as exc:
                self._json({"ok": False, "error": str(exc)}, 400)
                return
            dst = ckpt_path(job_id, name)
            key = "ckpt:%s/%s" % (job_id, name)
            try:
                got = self._receive(dst, key, MAX_CKPT_BYTES)
            except ValueError as exc:
                self._json({"ok": False, "error": str(exc)}, 411 if "Content-Length" in str(exc) else 400)
                return
            except OverflowError as exc:
                self._json({"ok": False, "error": str(exc)}, 413)
                return
            except FileExistsError as exc:
                self._json({"ok": False, "error": str(exc)}, 409)
                return
            with STATE["lock"]:
                STATE["ckpt_uploads"] += 1
                STATE["ckpt_bytes"] += got
            print("[ckpt] %s <- %d bytes in %.1fs" % (dst, got, time.time() - t0), flush=True)
            if name == "manifest.json":
                try:
                    prune_ckpt_dir(job_id)
                except Exception as exc:  # noqa: BLE001
                    print("[ckpt] prune failed: %r" % (exc,), flush=True)
            self._json({"ok": True, "path": dst, "size": got, "name": name, "job_id": job_id})
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            self._json({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}, 500)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="RVC upload receiver (HTTP, raw body)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=int(os.environ.get("RVC_UPLOAD_PORT", "19002")))
    ap.add_argument("--dir", default=os.environ.get("RVC_INCOMING_DIR", DEFAULT_DIR))
    ap.add_argument("--jobs-dir", default=DEFAULT_JOBS_DIR,
                    help="training jobs root; checkpoints go to <jobs-dir>/<job_id>/ckpt/")
    args = ap.parse_args(argv)
    STATE["dir"] = os.path.abspath(args.dir)
    STATE["jobs_dir"] = os.path.abspath(args.jobs_dir)
    os.makedirs(STATE["dir"], exist_ok=True)
    os.makedirs(STATE["jobs_dir"], exist_ok=True)
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.daemon_threads = True
    print("[upload] listening on http://%s:%d -> %s (ckpt -> %s)" %
          (args.host, args.port, STATE["dir"], STATE["jobs_dir"]), flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
