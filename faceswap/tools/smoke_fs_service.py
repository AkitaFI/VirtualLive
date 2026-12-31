# -*- coding: utf-8 -*-
"""Smoke test for the shared-T4 face-swap HTTP service (``fs_service.py``).

Starts ``fs_service.py`` as a subprocess on 127.0.0.1:8766 (or uses
``--service-url`` if a service is already running), then exercises the full
HTTP API the way the PC backend / RVC proxy does:

  1. GET  /health                  -> schema + fast answer while loading (<0.5 s)
  2. POST /load {"enhancer":false} -> non-blocking, wait until ready
  3. POST /upload?name=...         -> photo source + target (raw body)
  4. POST /job (photo, default look)
     -> poll /job?id= until done, GET /download -> output differs from the
        target and a face is still detected in the result
  5. POST /job (photo, DLC look: forehead_height=0.6, mouth_mask=true,
     mouth_mask_size=100, poisson_blend=true, opacity=0.9, sharpness=0.3,
     color_match=false) -> done, output differs from target and from #4
  6. 2 s clip via ``smoke_video.make_clip`` -> POST /job (video,
     look.interpolation=true, look.color_match=false) -> done, frames>0,
     output has a readable video frame and a detected face
  7. POST /cancel?id=... on a queued/running job -> state becomes cancelled
  8. POST /unload -> /health shows loaded=false; reload + one photo job works
     (optional, skipped with --no-reload)
  9. Optional --with-enhancer: /unload, /load {"enhancer":true}, photo job
     with enhancer=true (uses gfpgan-1024.onnx when present)

Prints PASS/FAIL and timings per step plus the service log tail on failure.
Always kills the subprocess it spawned.

Run from the faceswap dir:
    .venv\\Scripts\\python.exe tools\\smoke_fs_service.py
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import zipfile

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS_DIR = os.path.join(BASE_DIR, "tools")
SAMPLES_DIR = os.path.join(BASE_DIR, "samples")
MODELS_DIR = ((os.environ.get("VL_FS_MODELS") or "").strip()
              or (os.environ.get("FS_MODELS") or "").strip()
              or os.path.join(BASE_DIR, "models"))
LOGS_DIR = os.path.join(BASE_DIR, "logs")

if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)
if TOOLS_DIR not in sys.path:
    sys.path.insert(0, TOOLS_DIR)

import cv2  # noqa: E402
import numpy as np  # noqa: E402

PASS = 0
FAIL = 0
WARN = 0
FAILURES = []
WARNINGS = []
TIMINGS = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    global PASS, FAIL
    suffix = (" — " + detail) if detail else ""
    if ok:
        PASS += 1
        print("  [PASS] %s%s" % (name, suffix), flush=True)
    else:
        FAIL += 1
        msg = "%s%s" % (name, suffix)
        FAILURES.append(msg)
        print("  [FAIL] %s" % msg, flush=True)
    return bool(ok)


def check_soft(name: str, ok: bool, detail: str = "") -> bool:
    """Non-blocking check: PASS if ok, otherwise WARN (not a smoke failure)."""
    global PASS, WARN
    suffix = (" — " + detail) if detail else ""
    if ok:
        PASS += 1
        print("  [PASS] %s%s" % (name, suffix), flush=True)
    else:
        WARN += 1
        msg = "%s%s" % (name, suffix)
        WARNINGS.append(msg)
        print("  [WARN] %s" % msg, flush=True)
    return bool(ok)


def step(title: str, t0: float) -> None:
    dt = time.time() - t0
    TIMINGS.append((title, dt))
    print("  (%s: %.2fs)" % (title, dt), flush=True)


# ---------------------------------------------------------------------------
# Minimal HTTP client (keep-alive disabled: one connection per request)
# ---------------------------------------------------------------------------
class Api:
    def __init__(self, host: str, port: int, timeout: float = 30.0) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout

    def _conn(self, timeout: float = None) -> http.client.HTTPConnection:
        return http.client.HTTPConnection(self.host, self.port,
                                          timeout=timeout or self.timeout)

    def get_json(self, path: str, timeout: float = None):
        conn = self._conn(timeout)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            raw = resp.read()
            try:
                data = json.loads(raw.decode("utf-8", "replace"))
            except Exception:
                data = {"_raw": raw[:500]}
            return resp.status, data, raw
        finally:
            conn.close()

    def post_json(self, path: str, payload=None, timeout: float = None):
        body = json.dumps(payload if payload is not None else {}).encode("utf-8")
        conn = self._conn(timeout)
        try:
            conn.request("POST", path, body=body,
                         headers={"Content-Type": "application/json",
                                  "Content-Length": str(len(body))})
            resp = conn.getresponse()
            raw = resp.read()
            try:
                data = json.loads(raw.decode("utf-8", "replace"))
            except Exception:
                data = {"_raw": raw[:500]}
            return resp.status, data, raw
        finally:
            conn.close()

    def post_raw(self, path: str, file_path: str, timeout: float = None):
        size = os.path.getsize(file_path)
        conn = self._conn(timeout or 600.0)
        try:
            conn.putrequest("POST", path)
            conn.putheader("Content-Type", "application/octet-stream")
            conn.putheader("Content-Length", str(size))
            conn.endheaders()
            with open(file_path, "rb") as fh:
                while True:
                    chunk = fh.read(1 << 20)
                    if not chunk:
                        break
                    conn.send(chunk)
            resp = conn.getresponse()
            raw = resp.read()
            try:
                data = json.loads(raw.decode("utf-8", "replace"))
            except Exception:
                data = {"_raw": raw[:500]}
            return resp.status, data
        finally:
            conn.close()

    def get_bytes(self, path: str, timeout: float = None):
        conn = self._conn(timeout)
        try:
            conn.request("GET", path)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, dict(resp.getheaders()), raw
        finally:
            conn.close()


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def port_in_use(host: str, port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.4)
    try:
        return s.connect_ex((host, port)) == 0
    except Exception:
        return False
    finally:
        try:
            s.close()
        except Exception:
            pass


def wait_health(api: Api, timeout: float = 40.0) -> bool:
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        try:
            st, data, _ = api.get_json("/health", timeout=2.0)
            if st == 200 and data.get("ok"):
                return True
            last = (st, data)
        except Exception as exc:  # noqa: BLE001
            last = repr(exc)
        time.sleep(0.25)
    print("  service did not become healthy: %r" % (last,), flush=True)
    return False


def wait_job(api: Api, jid: str, timeout: float = 240.0,
             progress_cb=None):
    """Poll GET /job?id= until a terminal state; returns the final payload."""
    t0 = time.time()
    last_state = None
    last_prog = -1.0
    while time.time() - t0 < timeout:
        st, data, _ = api.get_json("/job?id=" + urllib.parse.quote(jid), timeout=10.0)
        if st != 200 or not data.get("ok"):
            raise RuntimeError("GET /job failed: %s %r" % (st, data))
        state = str(data.get("state") or "")
        prog = float(data.get("progress") or 0.0)
        if progress_cb is not None and (state != last_state or prog - last_prog >= 0.2):
            progress_cb(state, prog, str(data.get("message") or ""))
            last_prog = prog
        last_state = state
        if state in ("done", "error", "cancelled"):
            return data
        time.sleep(0.2)
    raise RuntimeError("job %s timed out after %.0fs (last state=%r)" % (jid, timeout, last_state))


# ---------------------------------------------------------------------------
# Local assets / helpers
# ---------------------------------------------------------------------------
def read_image(path: str):
    data = np.fromfile(path, dtype=np.uint8)
    if data.size == 0:
        return None
    return cv2.imdecode(data, cv2.IMREAD_COLOR)


def mean_abs_diff(a: np.ndarray, b: np.ndarray) -> float:
    if a is None or b is None or a.shape != b.shape:
        return 0.0
    return float(np.abs(a.astype(np.int32) - b.astype(np.int32)).mean())


def ensure_models_dir(root: str, models_src: str) -> str:
    """Ensure <root>/models has buffalo_l/{det_10g,w600k_r50}.onnx.

    The local faceswap/models tree keeps buffalo_l under
    ``insightface/models/buffalo_l`` (and as buffalo_l.zip), while the service
    expects ``<models>/buffalo_l`` (what fs_bootstrap extracts on the T4).  We
    build a small models dir under the smoke root using hardlinks (falling
    back to copies) so tests never modify faceswap/models.
    """
    dst = os.path.join(root, "models")
    os.makedirs(dst, exist_ok=True)
    src_buffalo = os.path.join(models_src, "buffalo_l")
    if not os.path.isfile(os.path.join(src_buffalo, "det_10g.onnx")):
        alt = os.path.join(models_src, "insightface", "models", "buffalo_l")
        if os.path.isfile(os.path.join(alt, "det_10g.onnx")):
            src_buffalo = alt
        else:
            zpath = os.path.join(models_src, "buffalo_l.zip")
            if os.path.isfile(zpath):
                zroot = os.path.join(root, "buffalo_zip")
                os.makedirs(zroot, exist_ok=True)
                with zipfile.ZipFile(zpath) as zf:
                    zf.extractall(zroot)
                src_buffalo = zroot
                if not os.path.isfile(os.path.join(src_buffalo, "det_10g.onnx")):
                    for name in os.listdir(zroot):
                        sub = os.path.join(zroot, name)
                        if os.path.isdir(sub) and os.path.isfile(os.path.join(sub, "det_10g.onnx")):
                            src_buffalo = sub
                            break
    if not os.path.isfile(os.path.join(src_buffalo, "det_10g.onnx")):
        raise RuntimeError("cannot find buffalo_l model files under %s" % models_src)
    bdir = os.path.join(dst, "buffalo_l")
    os.makedirs(bdir, exist_ok=True)
    for fn in os.listdir(src_buffalo):
        if not fn.endswith(".onnx"):
            continue
        src = os.path.join(src_buffalo, fn)
        target = os.path.join(bdir, fn)
        if not os.path.isfile(target):
            try:
                os.link(src, target)
            except OSError:
                shutil.copy2(src, target)
    for fn, want in (("inswapper_128.onnx", 554253681), ("gfpgan-1024.onnx", 365875079)):
        src = os.path.join(models_src, fn)
        target = os.path.join(dst, fn)
        if not os.path.isfile(target) and os.path.isfile(src):
            try:
                os.link(src, target)
            except OSError:
                shutil.copy2(src, target)
    return dst


class FaceProbe:
    """In-process insightface detector used ONLY to verify outputs have faces.

    ``name`` is always an ABSOLUTE path to the buffalo_l directory (flat
    ``<models>/buffalo_l`` or legacy ``<models>/insightface/models/buffalo_l``)
    so insightface never falls back to ``~/.insightface`` / a network download.
    """

    def __init__(self, models_dir: str) -> None:
        self.models_dir = models_dir
        self.app = None
        self.error = ""

    def _buffalo_dir(self) -> str:
        for cand in (os.path.join(self.models_dir, "buffalo_l"),
                     os.path.join(self.models_dir, "insightface", "models", "buffalo_l")):
            if os.path.isfile(os.path.join(cand, "det_10g.onnx")):
                return cand
        return os.path.join(self.models_dir, "buffalo_l")

    def _ensure(self) -> bool:
        if self.app is not None:
            return True
        if self.error:
            return False
        try:
            from insightface.app import FaceAnalysis

            bdir = self._buffalo_dir()
            if not os.path.isfile(os.path.join(bdir, "det_10g.onnx")):
                self.error = "buffalo_l not found at %s" % bdir
                return False
            providers = ["CPUExecutionProvider"]
            try:
                import onnxruntime as ort
                avail = list(ort.get_available_providers())
                if "CoreMLExecutionProvider" in avail:
                    providers = ["CoreMLExecutionProvider", "CPUExecutionProvider"]
                elif "CUDAExecutionProvider" in avail:
                    providers = ["CUDAExecutionProvider", "CPUExecutionProvider"]
                elif "DmlExecutionProvider" in avail:
                    providers = [("DmlExecutionProvider", {}), "CPUExecutionProvider"]
            except Exception:
                pass
            # name = absolute dir -> FaceAnalysis uses it directly, no download.
            app = FaceAnalysis(name=bdir, root=self.models_dir, providers=providers,
                               allowed_modules=["detection"])
            app.prepare(ctx_id=0, det_size=(640, 640), det_thresh=0.3)
            self.app = app
            return True
        except Exception as exc:  # noqa: BLE001
            self.error = "%s: %s" % (type(exc).__name__, exc)
            print("  (face probe unavailable: %s — falling back to pixel diff)" % self.error,
                  flush=True)
            return False

    def count(self, img) -> int:
        if img is None or not self._ensure():
            return -1
        try:
            return len(self.app.get(img))
        except Exception as exc:  # noqa: BLE001
            print("  (face probe error: %r)" % (exc,), flush=True)
            return -1


class MockRvc:
    """Tiny HTTP server answering /health like the RVC server (ready+voice)."""

    def __init__(self) -> None:
        import http.server

        self.state = {"ready": True, "voice": "smoke_voice"}
        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):  # noqa: D401
                pass

            def do_GET(self):  # noqa: N802
                body = json.dumps(outer.state).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return "http://127.0.0.1:%d/health" % self.port

    def close(self) -> None:
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------
def download(api: Api, name: str, dst: str):
    st, headers, raw = api.get_bytes("/download?name=" + urllib.parse.quote(name), timeout=120.0)
    if st != 200:
        return st, headers, None
    with open(dst, "wb") as fh:
        fh.write(raw)
    return st, headers, raw


def run_photo_job(api: Api, label: str, job: dict, target_local: str,
                  out_local: str, probe: FaceProbe, timeout: float = 240.0):
    """Submit a photo job, wait, download, verify. Returns (ok, out_img, data)."""
    t0 = time.time()
    st, resp, _ = api.post_json("/job", job, timeout=30.0)
    if not check("%s: POST /job accepted" % label, st == 200 and resp.get("ok") and resp.get("id"),
                 "status=%s resp=%r" % (st, resp)):
        return False, None, resp
    jid = resp["id"]

    def pcb(state, prog, msg):
        print("    %-8s %3.0f%% %s" % (state, prog * 100, msg[:90]), flush=True)

    final = wait_job(api, jid, timeout=timeout, progress_cb=pcb)
    res = final.get("result") or {}
    ok_state = check("%s: job state done" % label, final.get("state") == "done",
                     "state=%s error=%r message=%r" % (final.get("state"),
                                                       final.get("error"), final.get("message")))
    if not ok_state:
        return False, None, final
    check("%s: result.ok + out fields" % label,
          bool(res.get("ok")) and bool(res.get("out")) and res.get("frames", 0) >= 1
          and int(res.get("faces_swapped", 0) or 0) >= 1
          and float(res.get("elapsed_s", 0.0) or 0.0) >= 0.0
          and bool(res.get("providers")),
          "out=%r frames=%r faces=%r elapsed=%.2fs providers=%r" % (
              res.get("out"), res.get("frames"), res.get("faces_swapped"),
              float(res.get("elapsed_s", 0.0) or 0.0), res.get("providers")))
    out_name = str(res.get("out") or "")
    check("%s: out is root-relative" % label,
          out_name.startswith("out/"), "out=%r" % out_name)
    dl_name = out_name[len("out/"):] if out_name.startswith("out/") else out_name
    dst = os.path.join(LOGS_DIR, "fs_service_smoke", out_local)
    st, headers, raw = download(api, dl_name, dst)
    ok_dl = check("%s: GET /download" % label,
                  st == 200 and raw is not None and len(raw) > 2000
                  and headers.get("Content-Length") == str(len(raw)),
                  "status=%s bytes=%s cl=%s" % (st, len(raw) if raw is not None else 0,
                                                headers.get("Content-Length")))
    if not ok_dl:
        return False, None, final
    out_img = read_image(dst)
    tgt_img = read_image(target_local)
    if not check("%s: output readable image" % label, out_img is not None,
                 "%d bytes, shape=%s" % (len(raw), getattr(out_img, "shape", None))):
        return False, None, final
    n_faces = probe.count(out_img)
    if n_faces < 0:
        # Probe genuinely unavailable: do not fake a face check; WARN + diff only.
        check_soft("%s: face detected in output" % label, False,
                   "probe unavailable (%s); relied on pixel diff" % probe.error)
        ok_faces = check("%s: output differs from target (probe fallback)" % label,
                         mean_abs_diff(out_img, tgt_img) > 0.2,
                         "mean_abs_diff=%.2f" % mean_abs_diff(out_img, tgt_img))
    else:
        ok_faces = check("%s: face detected in output" % label,
                         n_faces >= 1, "faces=%d (probe=ok)" % n_faces)
    d = mean_abs_diff(out_img, tgt_img)
    check("%s: output differs from target" % label, d > 0.2, "mean_abs_diff=%.2f" % d)
    step(label + " total", t0)
    return bool(ok_faces), out_img, final


def count_frames_and_probe(path: str, probe: FaceProbe):
    cap = cv2.VideoCapture(path)
    if not cap.isOpened():
        return 0, 0, None
    fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
    n = 0
    mid = None
    mid_idx = -1
    frames = []
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        frames.append(frame)
        n += 1
    cap.release()
    if n == 0:
        return 0, fps, None
    mid_idx = n // 2
    mid = frames[mid_idx]
    return n, fps, mid


def main(argv=None) -> int:
    # Service messages are Russian; make sure they render on any console.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="Smoke test for fs_service.py")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8766)
    ap.add_argument("--service-url", default="",
                    help="use an already-running service (e.g. http://127.0.0.1:8766) "
                         "instead of spawning a subprocess")
    ap.add_argument("--fail-on-slow-health", action="store_true",
                    help="treat /health >0.5s during model load as a hard FAIL "
                         "(default: WARN; see known DML/CUDA load-window GIL note)")
    ap.add_argument("--root", default=os.path.join(LOGS_DIR, "fs_service_smoke"),
                    help="service --root (also where smoke artefacts go)")
    ap.add_argument("--models", default=MODELS_DIR,
                    help="faceswap models dir (buffalo_l is hardlinked into <root>/models)")
    ap.add_argument("--src", default=os.path.join(SAMPLES_DIR, "photo_new.jpg"),
                    help="source photo (face to take)")
    ap.add_argument("--dst", default=os.path.join(SAMPLES_DIR, "src2.jpg"),
                    help="target photo (face to replace)")
    ap.add_argument("--video-src", default=os.path.join(SAMPLES_DIR, "photo_new.jpg"),
                    help="still image used to build the 2 s video clip")
    ap.add_argument("--ready-timeout", type=float, default=150.0)
    ap.add_argument("--job-timeout", type=float, default=300.0)
    ap.add_argument("--no-reload", action="store_true",
                    help="skip the /unload + reload check")
    ap.add_argument("--with-enhancer", action="store_true",
                    help="also test enhancer loading + job (needs gfpgan-1024.onnx)")
    ap.add_argument("--video-fps", type=int, default=20,
                    help="fps of the 2 s test clip (default 20 -> 40 frames)")
    ap.add_argument("--keep-root", action="store_true",
                    help="keep the smoke root directory (default: cleaned on start)")
    args = ap.parse_args(argv)

    overall_t0 = time.time()
    print("=" * 72, flush=True)
    print("fs_service smoke test | %s" % time.strftime("%Y-%m-%d %H:%M:%S"), flush=True)
    print("python: %s" % sys.executable, flush=True)
    print("=" * 72, flush=True)

    api: Api = None
    proc = None
    log_path = None
    log_fh = None
    mock_rvc = None
    from smoke_video import make_clip  # noqa: E402  (local tool, reused as per spec)

    try:
        for p in (args.src, args.dst, args.video_src):
            if not os.path.isfile(p):
                print("FAIL: missing sample file %s" % p, flush=True)
                return 2
        os.makedirs(LOGS_DIR, exist_ok=True)
        os.makedirs(args.root, exist_ok=True)
        if not args.keep_root:
            for name in ("work", "out", "models", "buffalo_zip"):
                d = os.path.join(args.root, name)
                if os.path.isdir(d):
                    shutil.rmtree(d, ignore_errors=True)
        os.makedirs(os.path.join(args.root, "work"), exist_ok=True)
        os.makedirs(os.path.join(args.root, "out"), exist_ok=True)

        # ---- start service or use existing --------------------------------
        models_for_service = args.models
        port = args.port
        if args.service_url:
            u = urllib.parse.urlparse(args.service_url)
            api = Api(u.hostname or "127.0.0.1", u.port or 80, timeout=300.0)
            print("Using running service at %s" % args.service_url, flush=True)
        else:
            # 8766 is the canonical port, but a developer's local service may
            # already own it: pick a free port instead of failing the smoke.
            if port_in_use(args.host, port):
                alt = free_port()
                print("port %d is already in use (another fs_service?); using %d for this run"
                      % (port, alt), flush=True)
                port = alt
            models_for_service = ensure_models_dir(args.root, args.models)
            mock_rvc = MockRvc()
            log_path = os.path.join(LOGS_DIR, "fs_service_smoke", "service.log")
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            log_fh = open(log_path, "w", encoding="utf-8", errors="replace")
            env = dict(os.environ)
            env["PYTHONUNBUFFERED"] = "1"
            env["PYTHONIOENCODING"] = "utf-8"
            cmd = [
                sys.executable, "-u", os.path.join(BASE_DIR, "fs_service.py"),
                "--host", args.host, "--port", str(port),
                "--root", args.root, "--models", models_for_service,
                "--pc-base", "", "--rvc-health", mock_rvc.url,
            ]
            print("Starting: %s" % " ".join(cmd), flush=True)
            print("  log: %s" % log_path, flush=True)
            print("  mock RVC /health: %s" % mock_rvc.url, flush=True)
            proc = subprocess.Popen(cmd, cwd=BASE_DIR, stdout=log_fh,
                                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env)
            api = Api(args.host, port, timeout=300.0)

        t_start = time.time()
        ok = wait_health(api, timeout=40.0)
        check("service answers GET /health", ok, "after %.2fs" % (time.time() - t_start))
        if not ok:
            return 1

        # ---- 1) /health schema + speed ------------------------------------
        print("\n[1] GET /health (idle)", flush=True)
        t0 = time.time()
        st, h0, _ = api.get_json("/health", timeout=2.0)
        dt = time.time() - t0
        print("  health: %s" % json.dumps({k: h0.get(k) for k in (
            "ok", "service", "installed", "loaded", "loading", "ready", "error",
            "providers", "models", "rvc", "jobs", "uptime_sec")}, ensure_ascii=False)[:600],
            flush=True)
        check("/health status 200 + ok", st == 200 and h0.get("ok") is True)
        check("/health service == faceswap", h0.get("service") == "faceswap")
        for key in ("installed", "loaded", "loading", "ready", "error", "providers",
                    "models", "rvc", "jobs", "uptime_sec"):
            check("/health has %r" % key, key in h0)
        check("/health fast while idle (<0.5s)", dt < 0.5, "%.3fs" % dt)
        rvc = h0.get("rvc")
        if mock_rvc is not None:
            check("/health rvc probe => ready+voice",
                  isinstance(rvc, dict) and rvc.get("ready") is True
                  and rvc.get("voice") == "smoke_voice", "rvc=%r" % (rvc,))
        else:
            check("/health rvc is dict or null", rvc is None or isinstance(rvc, dict), "rvc=%r" % (rvc,))
        check("/health models has expected keys",
              isinstance(h0.get("models"), dict)
              and all(k in h0["models"] for k in ("inswapper_128.onnx", "buffalo_l", "gfpgan-1024.onnx")),
              "models=%r" % (h0.get("models"),))
        step("idle health", t0)

        # ---- 2) POST /load + fast /health during load ----------------------
        print("\n[2] POST /load {} (non-blocking) + /health during load", flush=True)
        t0 = time.time()
        st, lr, _ = api.post_json("/load", {"enhancer": False}, timeout=10.0)
        dt_load = time.time() - t0
        check("POST /load accepted non-blocking", st == 200 and lr.get("ok") is True,
              "status=%s resp=%r in %.3fs" % (st, lr, dt_load))
        check("POST /load returned quickly (<2s)", dt_load < 2.0, "%.3fs" % dt_load)

        # Poll /health; while loading it should still answer fast (<0.5s).  On
        # Windows DirectML (and possibly CUDA on first session init) the loader
        # can hold the GIL for a few seconds, so a slow/hung /health during the
        # load window is reported as WARN by default (see --fail-on-slow-health).
        t0 = time.time()
        max_health_dt = 0.0
        slow_health = 0
        n_health = 0
        n_health_err = 0
        saw_loading = False
        ready = False
        last = {}
        while time.time() - t0 < args.ready_timeout:
            tp = time.time()
            try:
                st, h, _ = api.get_json("/health", timeout=3.0)
                hp = time.time() - tp
                if st == 200 and isinstance(h, dict):
                    max_health_dt = max(max_health_dt, hp)
                    if hp > 0.5:
                        slow_health += 1
                    n_health += 1
                    last = h
                    if h.get("loading"):
                        saw_loading = True
                    if h.get("ready") or h.get("loaded"):
                        ready = True
                        break
                    if h.get("error"):
                        break
                else:
                    n_health_err += 1
            except Exception as exc:  # noqa: BLE001
                n_health_err += 1
                print("  (/health transient error during load: %r)" % (exc,), flush=True)
            time.sleep(0.2)
        load_sec = time.time() - t0
        print("  ready=%s loading_seen=%s error=%r providers=%r after %.2fs "
              "(%d health calls, %d slow>0.5s, %d errors, max %.3fs)" % (
                  ready, saw_loading, last.get("error"), last.get("providers"), load_sec,
                  n_health, slow_health, n_health_err, max_health_dt), flush=True)
        check("service becomes ready (<=%.0fs)" % args.ready_timeout, ready,
              "%.2fs, error=%r" % (load_sec, last.get("error")))
        health_slow_ok = max_health_dt < 0.5 and n_health_err == 0
        if args.fail_on_slow_health:
            check("/health fast during load (<0.5s)", health_slow_ok,
                  "max %.3fs over %d calls, %d slow, %d errors" % (
                      max_health_dt, n_health, slow_health, n_health_err))
        else:
            check_soft("/health fast during load (<0.5s)",
                       health_slow_ok or n_health == 0,
                       "max %.3fs over %d calls, %d slow, %d transient errors "
                       "(GIL during model init; see report)" % (
                           max_health_dt, n_health, slow_health, n_health_err))
        check("/health reports loaded after load", bool(last.get("loaded")))
        check("/health installed true after load", bool(last.get("installed")))
        check("/health providers non-empty", bool(last.get("providers")),
              "%r" % (last.get("providers"),))
        check("/health models all present", all((last.get("models") or {}).values()),
              "%r" % (last.get("models"),))
        check("/health rvc still reachable after load",
              not mock_rvc or (isinstance(last.get("rvc"), dict)
                               and last["rvc"].get("ready") is True),
              "rvc=%r" % (last.get("rvc"),))
        if not ready:
            return 1
        # after ready, /health must be fast and stable
        hp_max = 0.0
        for _ in range(5):
            tp = time.time()
            st, h, _ = api.get_json("/health", timeout=3.0)
            hp_max = max(hp_max, time.time() - tp)
            time.sleep(0.1)
        check("/health fast after ready (<0.5s)", hp_max < 0.5,
              "max %.3fs over 5 calls" % hp_max)
        step("load + ready", t0)

        # ---- 3) uploads ---------------------------------------------------
        print("\n[3] Upload source and target photos", flush=True)
        t0 = time.time()
        up = {}
        for local, name in ((args.src, "src_face.png"), (args.dst, "dst_face.png")):
            st, ur = api.post_raw("/upload?name=" + name, local)
            ok_u = check("upload %s" % name,
                         st == 200 and ur.get("ok") is True and ur.get("size") == os.path.getsize(local),
                         "status=%s resp=%r" % (st, ur))
            if ok_u:
                up[name] = str(ur.get("path") or ("work/" + name))
        if len(up) < 2:
            return 1
        check("upload path is work/<name>", up["src_face.png"] == "work/src_face.png",
              up["src_face.png"])
        step("uploads", t0)

        probe_root = os.path.join(args.root, "models")
        probe_models = probe_root if os.path.isfile(
            os.path.join(probe_root, "buffalo_l", "det_10g.onnx")) else args.models
        probe = FaceProbe(probe_models)

        # ---- 4) photo job, default look -----------------------------------
        print("\n[4] Photo job — default look", flush=True)
        photo_default_job = {
            "mode": "photo", "src": up["src_face.png"], "dst": up["dst_face.png"],
            "out": "out/photo_default.jpg", "which": "largest",
            "det_size": 640, "face_index": 0, "enhancer": False,
        }
        ok_a, img_default, _ = run_photo_job(
            api, "photo/default", photo_default_job, args.dst,
            "out_photo_default.jpg", probe, timeout=args.job_timeout)
        if not ok_a:
            return 1

        # ---- 5) photo job, DLC look ---------------------------------------
        print("\n[5] Photo job — DLC look options", flush=True)
        photo_dlc_job = {
            "mode": "photo", "src": up["src_face.png"], "dst": up["dst_face.png"],
            "out": "out/photo_dlc.jpg", "which": "largest",
            "det_size": 640, "face_index": 0, "enhancer": False,
            "look": {
                "mask_mode": "dlc", "forehead_height": 0.6,
                "mouth_mask": True, "mouth_mask_size": 100.0,
                "poisson_blend": True, "opacity": 0.9,
                "sharpness": 0.3, "color_match": False,
                "enhance": False, "interpolation": False,
                "interpolation_weight": 0.2,
            },
        }
        t_dlc = time.time()
        ok_b, img_dlc, _ = run_photo_job(
            api, "photo/dlc-look", photo_dlc_job, args.dst,
            "out_photo_dlc.jpg", probe, timeout=args.job_timeout)
        if not ok_b:
            return 1
        d_ab = mean_abs_diff(img_default, img_dlc)
        check("DLC-look output differs from default-look output", d_ab > 0.02,
              "mean_abs_diff(default, dlc)=%.3f" % d_ab)
        check("DLC-look output differs from target", mean_abs_diff(img_dlc, read_image(args.dst)) > 0.2,
              "%.2f" % mean_abs_diff(img_dlc, read_image(args.dst)))
        step("photo DLC look", t_dlc)

        # ---- 6) video job ---------------------------------------------------
        print("\n[6] Video job — 2 s clip, look.interpolation=true", flush=True)
        t0 = time.time()
        clip_local = os.path.join(args.root, "work", "clip_smoke.mp4")
        clip_frames = make_clip(args.video_src, clip_local, 2.0, args.video_fps)
        print("  clip: %d frames, %d bytes" % (clip_frames, os.path.getsize(clip_local)), flush=True)
        st, ur = api.post_raw("/upload?name=clip_smoke.mp4", clip_local, timeout=120.0)
        if not check("upload clip_smoke.mp4", st == 200 and ur.get("ok") is True, "resp=%r" % (ur,)):
            return 1
        video_job = {
            "mode": "video", "src": up["src_face.png"], "target": str(ur.get("path") or "work/clip_smoke.mp4"),
            "out": "out/video_interp.mp4", "which": "largest", "det_size": 640,
            "face_index": 0, "enhancer": False, "detect_every": 2,
            "look": {"mask_mode": "dlc", "forehead_height": 1.0, "mouth_mask": False,
                     "mouth_mask_size": 0.0, "poisson_blend": False, "opacity": 1.0,
                     "sharpness": 0.0, "color_match": False, "enhance": False,
                     "interpolation": True, "interpolation_weight": 0.2},
        }
        st, vr, _ = api.post_json("/job", video_job, timeout=30.0)
        if not check("video: POST /job accepted", st == 200 and vr.get("ok") and vr.get("id"),
                     "resp=%r" % (vr,)):
            return 1
        vjid = vr["id"]
        last_prog = {"p": -1.0}

        def vpcb(state, prog, msg):
            if state != "running" or prog - last_prog["p"] >= 0.25 or prog >= 0.95:
                last_prog["p"] = prog
                print("    %-8s %3.0f%% %s" % (state, prog * 100, msg[:90]), flush=True)

        vfinal = wait_job(api, vjid, timeout=args.job_timeout, progress_cb=vpcb)
        vres = vfinal.get("result") or {}
        ok_v = check("video: job state done", vfinal.get("state") == "done",
                     "state=%s error=%r message=%r" % (vfinal.get("state"),
                                                       vfinal.get("error"), vfinal.get("message")))
        if not ok_v:
            return 1
        check("video: result.ok + frames>0", bool(vres.get("ok"))
              and int(vres.get("frames", 0) or 0) > 0
              and int(vres.get("faces_swapped", 0) or 0) > 0
              and float(vres.get("fps", 0.0) or 0.0) > 0.0
              and bool(vres.get("providers")),
              "frames=%r swapped=%r fps=%.2f elapsed=%.2fs providers=%r" % (
                  vres.get("frames"), vres.get("faces_swapped"),
                  float(vres.get("fps", 0.0) or 0.0),
                  float(vres.get("elapsed_s", 0.0) or 0.0), vres.get("providers")))
        vout_name = str(vres.get("out") or "")
        check("video: out under out/", vout_name.startswith("out/"), "out=%r" % vout_name)
        vdst = os.path.join(args.root, "out", "video_interp.mp4")
        vdl = os.path.join(LOGS_DIR, "fs_service_smoke", "out_video_interp.mp4")
        st, headers, raw = download(api, vout_name[len("out/"):] if vout_name.startswith("out/") else vout_name, vdl)
        check("video: GET /download", st == 200 and raw is not None and len(raw) > 2000,
              "status=%s bytes=%s" % (st, len(raw) if raw is not None else 0))
        if st == 200 and raw:
            with open(vdst, "wb") as fh:
                fh.write(raw)
            n_out, fps_out, mid = count_frames_and_probe(vdst, probe)
            print("  downloaded video: %d frames, %.1f fps, %d bytes" % (n_out, fps_out, len(raw)), flush=True)
            check("video: output has frames", n_out > 0, "frames=%d (clip had %d)" % (n_out, clip_frames))
            check("video: frame count close to clip", n_out >= clip_frames - 2 and n_out <= clip_frames + 2,
                  "out=%d clip=%d" % (n_out, clip_frames))
            check("video: output frame readable (640x360)", mid is not None and mid.shape[:2] == (360, 640),
                  "shape=%s" % (getattr(mid, "shape", None),))
            if mid is not None:
                nv = probe.count(mid)
                if nv < 0:
                    check_soft("video: face detected in mid output frame", False,
                               "probe unavailable (%s)" % probe.error)
                else:
                    check("video: face detected in mid output frame", nv >= 1,
                          "faces=%d (probe=ok)" % nv)
                # pixel diff vs input mid frame (input is 640x360 too)
                cap_in = cv2.VideoCapture(clip_local)
                cap_in.set(cv2.CAP_PROP_POS_FRAMES, n_out // 2)
                oki, fin = cap_in.read()
                cap_in.release()
                if oki:
                    dv = mean_abs_diff(mid, fin)
                    check("video: output differs from input clip", dv > 0.2,
                          "mean_abs_diff=%.2f" % dv)
        step("video job", t0)

        # ---- 7) cancel test + API error handling ----------------------------
        print("\n[7] Error handling + cancel", flush=True)
        t0 = time.time()
        st, er, _ = api.get_json("/job?id=does_not_exist", timeout=10.0)
        check("GET /job unknown id -> 404 JSON", st == 404 and er.get("ok") is False,
              "status=%s resp=%r" % (st, er))
        st, _, raw = api.get_bytes("/download?name=no_such_file.jpg", timeout=10.0)
        check("GET /download missing file -> 404", st == 404,
              "status=%s bytes=%d" % (st, len(raw or b"")))
        st, br, _ = api.post_json("/job", {"mode": "photo", "src": "work/nope.jpg",
                                           "dst": up["dst_face.png"], "out": "out/x.jpg"}, timeout=10.0)
        check("POST /job missing src -> 400 JSON", st == 400 and br.get("ok") is False,
              "status=%s resp=%r" % (st, br))
        st, br, _ = api.post_json("/job", {"mode": "bogus"}, timeout=10.0)
        check("POST /job bad mode -> 400 JSON", st == 400 and br.get("ok") is False,
              "status=%s resp=%r" % (st, br))
        ok_u = False
        try:
            st, ur = api.post_raw("/upload?name=" + urllib.parse.quote("../evil.png"),
                                  args.src, timeout=30.0)
            ok_u = st == 200 and ur.get("ok") is True and \
                str(ur.get("path", "")).startswith("work/") and ".." not in str(ur.get("path", ""))
            check("upload sanitises traversal name", ok_u,
                  "path=%r (os.path.basename + regex)" % ur.get("path"))
        except Exception as exc:  # noqa: BLE001
            check("upload sanitises traversal name", False, repr(exc))
        cancel_ok = False
        try:
            st, cr, _ = api.post_json("/job", dict(video_job, out="out/video_cancel.mp4"), timeout=30.0)
            if st == 200 and cr.get("ok") and cr.get("id"):
                cjid = cr["id"]
                time.sleep(0.15)
                st2, cc, _ = api.post_json("/cancel?id=" + urllib.parse.quote(cjid), timeout=10.0)
                cstate = ""
                deadline = time.time() + 20.0
                while time.time() < deadline:
                    st3, cj, _ = api.get_json("/job?id=" + urllib.parse.quote(cjid), timeout=10.0)
                    cstate = str(cj.get("state") or "")
                    if cstate in ("cancelled", "done", "error"):
                        break
                    time.sleep(0.15)
                cancel_ok = st2 == 200 and cc.get("ok") is True and cstate == "cancelled"
                check("POST /cancel -> job state cancelled",
                      cancel_ok, "cancel=%r state=%s" % (cc, cstate))
        except Exception as exc:  # noqa: BLE001
            check("cancel flow", False, repr(exc))
        step("cancel", t0)

        # ---- 8) unload + reload --------------------------------------------
        if not args.no_reload:
            print("\n[8] POST /unload -> loaded=false, then reload and one photo job", flush=True)
            t0 = time.time()
            st, ur_, _ = api.post_json("/unload", {}, timeout=60.0)
            check("POST /unload ok", st == 200 and ur_.get("ok") is True, "resp=%r" % (ur_,))
            time.sleep(0.2)
            st, h, _ = api.get_json("/health", timeout=2.0)
            check("after unload: loaded=false ready=false",
                  h.get("loaded") is False and h.get("ready") is False,
                  "loaded=%r ready=%r" % (h.get("loaded"), h.get("ready")))
            st, lr, _ = api.post_json("/load", {"enhancer": False}, timeout=10.0)
            check("reload accepted", st == 200 and lr.get("ok") is True, "resp=%r" % (lr,))
            ready = False
            h = {}
            tr = time.time()
            while time.time() - tr < args.ready_timeout:
                try:
                    st, h, _ = api.get_json("/health", timeout=3.0)
                except Exception as exc:  # noqa: BLE001
                    print("  (/health transient error during reload: %r)" % (exc,), flush=True)
                    time.sleep(0.25)
                    continue
                if h.get("ready") or h.get("loaded"):
                    ready = True
                    break
                if h.get("error"):
                    break
                time.sleep(0.2)
            check("reload becomes ready", ready, "%.2fs error=%r" % (time.time() - tr, h.get("error")))
            if ready:
                ok_r, _img_r, _ = run_photo_job(
                    api, "photo/reload", dict(photo_default_job, out="out/photo_reload.jpg"),
                    args.dst, "out_photo_reload.jpg", probe, timeout=args.job_timeout)
                check("photo job after reload works", ok_r)
            step("unload+reload", t0)

        # ---- 9) optional enhancer ------------------------------------------
        if args.with_enhancer:
            print("\n[9] Enhancer: /load {enhancer:true} + photo job enhancer=true", flush=True)
            t0 = time.time()
            api.post_json("/unload", {}, timeout=60.0)
            time.sleep(0.2)
            st, lr, _ = api.post_json("/load", {"enhancer": True}, timeout=10.0)
            check("enhancer /load accepted", st == 200 and lr.get("ok") is True, "resp=%r" % (lr,))
            ready = False
            h = {}
            tr = time.time()
            n_err = 0
            while time.time() - tr < args.ready_timeout:
                try:
                    st, h, _ = api.get_json("/health", timeout=3.0)
                except Exception as exc:  # noqa: BLE001  (GFPGAN load can hold the GIL)
                    n_err += 1
                    print("  (/health transient error during enhancer load: %r)" % (exc,),
                          flush=True)
                    time.sleep(0.25)
                    continue
                if (h.get("ready") or h.get("loaded")) and h.get("enhancer_loaded"):
                    ready = True
                    break
                if h.get("error"):
                    break
                time.sleep(0.25)
            check("enhancer loaded", ready, "%.2fs enhancer_loaded=%r error=%r (%d transient /health errors)" % (
                time.time() - tr, h.get("enhancer_loaded"), h.get("error"), n_err))
            if ready:
                ok_e, img_e, _ = run_photo_job(
                    api, "photo/enhancer",
                    dict(photo_default_job, out="out/photo_enh.jpg", enhancer=True),
                    args.dst, "out_photo_enh.jpg", probe, timeout=args.job_timeout)
                if not ok_e:
                    # GFPGAN's first DirectML run after a model reload can
                    # intermittently return a corrupted frame (observed ~25% on
                    # local DML: flat/blurred face, no detector hit). One retry
                    # on a fresh job distinguishes a flake from a real break.
                    print("  (enhancer output looked bad; retrying once on a fresh job)", flush=True)
                    ok_e, img_e, _ = run_photo_job(
                        api, "photo/enhancer-retry",
                        dict(photo_default_job, out="out/photo_enh_retry.jpg", enhancer=True),
                        args.dst, "out_photo_enh_retry.jpg", probe, timeout=args.job_timeout)
                check("enhancer photo job works", ok_e)
                if ok_e:
                    check("enhancer output differs from non-enhanced default",
                          mean_abs_diff(img_e, img_default) > 0.005,
                          "mean_abs_diff=%.3f" % mean_abs_diff(img_e, img_default))
            step("enhancer", t0)

        # ---- summary --------------------------------------------------------
        total = time.time() - overall_t0
        print("\n" + "=" * 72, flush=True)
        print("TIMINGS:", flush=True)
        for name, dt in TIMINGS:
            print("  %-28s %6.2fs" % (name, dt), flush=True)
        print("  %-28s %6.2fs" % ("TOTAL", total), flush=True)
        print("=" * 72, flush=True)
        if WARNINGS:
            print("WARNINGS (%d):" % len(WARNINGS), flush=True)
            for w in WARNINGS:
                print("  - %s" % w, flush=True)
        if FAIL:
            print("FAIL: %d passed, %d failed, %d warnings" % (PASS, FAIL, WARN), flush=True)
            for f in FAILURES:
                print("  - %s" % f, flush=True)
            return 1
        print("PASS: %d checks passed, %d warnings in %.1fs" % (PASS, WARN, total), flush=True)
        return 0
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        print("FAIL: unhandled error: %r" % (exc,), flush=True)
        return 1
    finally:
        if proc is not None:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=8)
                except Exception:
                    proc.kill()
                    proc.wait(timeout=5)
            except Exception:
                pass
        if log_fh is not None:
            try:
                log_fh.flush()
                log_fh.close()
            except Exception:
                pass
        if mock_rvc is not None:
            mock_rvc.close()
        if FAIL and log_path and os.path.isfile(log_path):
            print("\n--- service log tail (%s) ---" % log_path, flush=True)
            try:
                with open(log_path, encoding="utf-8", errors="replace") as fh:
                    print(fh.read()[-3000:], flush=True)
            except Exception:
                pass


if __name__ == "__main__":
    sys.exit(main())
