# -*- coding: utf-8 -*-
"""Offline smoke test for cross-machine training resume (no Colab / GPU needed).

Run with the bundled runtime (stdlib + project code only):

    VirtualLive\\runtime\\python\\python.exe voice\\tools\\smoke_train_resume.py
    VirtualLive\\runtime\\python\\python.exe voice\\tools\\smoke_train_resume.py -v

Checks:
  1. rvc_upload_server.py on a temp port/dir:
       - POST /train_ckpt?job_id=..&name=.. (small + large-ish ~8 MB body) -> stored
         under <jobs-dir>/<job_id>/ckpt/<name>; GET /train_ckpt?job_id lists it;
         GET /train_ckpt?...&name=.. returns the same bytes; bad job_id/name -> 400;
         path traversal names rejected; a .part file is never left behind.
  2. Static server on 19000 semantics: a plain http.server rooted at the app root
     serves /voice/train_jobs/<job_id>/ckpt/<name> (the PC static server is rooted
     at WS=app root; verified with a temp root that mirrors the layout).
  3. train_runner.py with a FAKE engine + FAKE standard_train script (no torch):
       - run 1 (fresh): fake trainer preprocesses, trains epochs 1..3, saves
         G_*/D_*/<name>_<e>e_<s>s.pth/config.json; runner uploads the latest
         checkpoint set to the receiver (epoch.txt note last) + voice.zip;
       - run 2 (new "VM": empty job dir, same job id): runner pulls the checkpoint
         from the static server into runs/<name>/, the fake trainer sees G_/D_ and
         continues from epoch+1 (never restarts at epoch 1, no --fresh), finishes,
         uploads the final zip.  Verified by the fake trainer's log.
       - a mid-write large G_ file must not be uploaded before it is complete
         (size-stable check), and the epoch note must be newer than the G/D files.
  4. train_manager recovery decision helper:
       - not lost long enough -> wait; lost > threshold -> recover with backoff
         (5,15,30,60) then fail after max attempts; cancelled -> never reconnect;
         hard failure -> recover immediately.
       - classify_status_result / looks_lost on representative strings:
         "Session 'rvc' not found", {"state":"unreachable"}, {"state":"missing"},
         tunnel down, real progress JSON, "TRAIN_FAIL ..." non-lost failure.
  5. Rename check: no "mimicore" in voice/train/**, train_manager.py,
     rvc_upload_server.py, training section of colab_runtime.py; standard_train.py
     exists and mimicore_train.py does not.

Exit code 0 = all checks passed.  Temp dirs are cleaned up; servers are stopped.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
VOICE_DIR = HERE.parent
WS = VOICE_DIR.parent
TRAIN_DIR = VOICE_DIR / "train"
PY = sys.executable
if str(VOICE_DIR) not in sys.path:
    sys.path.insert(0, str(VOICE_DIR))

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, fn):
    try:
        detail = fn()
        RESULTS.append((name, True, "" if detail is None else str(detail)))
        print("  PASS  %s%s" % (name, (" — " + str(detail)) if detail else ""), flush=True)
        return True
    except Exception as e:  # noqa: BLE001
        tb = traceback.format_exc()
        RESULTS.append((name, False, "%r" % (e,)))
        print("  FAIL  %s: %r" % (name, e), flush=True)
        print(tb, flush=True)
        return False


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def http_json(url: str, timeout: float = 30.0):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def http_post(url: str, data: bytes, timeout: float = 120.0):
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/octet-stream",
                                          "Content-Length": str(len(data))})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def wait_http(url: str, timeout: float = 15.0) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with urllib.request.urlopen(url, timeout=2):
                return True
        except Exception:  # noqa: BLE001
            time.sleep(0.2)
    return False


# --------------------------------------------------------------------------- #
# 1. rvc_upload_server: checkpoint receiver
# --------------------------------------------------------------------------- #
def test_upload_server(tmp: Path):
    port = free_port()
    inc = tmp / "incoming"
    jobs = tmp / "train_jobs"
    tmp.mkdir(parents=True, exist_ok=True)
    # stdout must go to a file (not a pipe): the receiver logs every upload and
    # a Windows anonymous pipe (4 KB) would block it once the buffer fills.
    recv_log = open(tmp / "receiver.log", "w", encoding="utf-8")
    proc = subprocess.Popen([PY, str(VOICE_DIR / "rvc_upload_server.py"), "--port", str(port),
                             "--dir", str(inc), "--jobs-dir", str(jobs)],
                            stdout=recv_log, stderr=subprocess.STDOUT, text=True)
    try:
        assert wait_http("http://127.0.0.1:%d/health" % port), "receiver did not start"
        base = "http://127.0.0.1:%d" % port
        # health mentions the jobs dir
        h = http_json(base + "/health")
        assert h.get("ok") and os.path.abspath(h.get("jobs_dir", "")) == str(jobs.resolve()), h
        # POST a big-ish checkpoint (8 MB random-ish bytes, deterministic)
        big = bytes((i * 37 + 11) % 256 for i in range(8 * 1024 * 1024))
        job = "demo_voice_20261231_120000"
        r = http_post(base + "/train_ckpt?job_id=%s&name=G_demo.pth" % job, big)
        assert r.get("ok") and r.get("size") == len(big), r
        dst = jobs / job / "ckpt" / "G_demo.pth"
        assert dst.is_file() and dst.stat().st_size == len(big), "file not saved under <jobs>/<job>/ckpt"
        assert dst.read_bytes() == big, "stored bytes differ"
        # a small file + note
        http_post(base + "/train_ckpt?job_id=%s&name=config.json" % job, b'{"x":1}')
        http_post(base + "/train_ckpt?job_id=%s&name=epoch.txt" % job, b"epoch=40/150 job=%s\n" % job.encode())
        # GET list
        lst = http_json(base + "/train_ckpt?job_id=" + job)
        names = {e["name"]: e["size"] for e in lst.get("files", [])}
        assert names.get("G_demo.pth") == len(big) and names.get("epoch.txt") and names.get("config.json"), names
        # GET raw file
        with urllib.request.urlopen(base + "/train_ckpt?job_id=%s&name=G_demo.pth" % job, timeout=30) as resp:
            assert resp.read() == big, "GET raw bytes differ"
        # no .part leftovers
        left = [p.name for p in (jobs / job / "ckpt").iterdir() if ".part" in p.name]
        assert not left, left
        # validation: bad job id / name / traversal / partial name -> 400
        for q in ("job_id=../evil&name=G_x.pth", "job_id=" + job + "&name=..%2Fevil.pth",
                  "job_id=" + job + "&name=G_x.pth.part", "job_id=" + job + "&name=.hidden",
                  "job_id=&name=G_x.pth"):
            try:
                http_post(base + "/train_ckpt?" + q, b"x")
                raise AssertionError("accepted bad query: " + q)
            except urllib.error.HTTPError as e:
                assert e.code == 400, (q, e.code)
        # voice.zip upload still works (regression)
        z = http_post(base + "/upload?name=demo.zip", b"PK\x03\x04fakezip")
        assert z.get("ok") and (inc / "demo.zip").is_file(), z
        # checkpoint pruning: keep current + previous generation, drop legacy names
        http_post(base + "/train_ckpt?job_id=%s&name=G_2333333.pth" % job, b"legacyG")
        http_post(base + "/train_ckpt?job_id=%s&name=old_1e_10s.pth" % job, b"oldweight")
        for stem, ep in (("gen00010_0100", 10), ("gen00020_0200", 20), ("gen00030_0300", 30)):
            for kind in ("G", "D", "w"):
                http_post(base + "/train_ckpt?job_id=%s&name=%s__%s.pth" % (job, stem, kind), b"x" * 10)
            man = {"epoch": ep, "step": ep * 10, "stem": stem,
                   "files": [{"kind": "G", "name": stem + "__G.pth", "size": 10, "src": "G_2333333.pth", "dst": "G_2333333.pth"},
                             {"kind": "D", "name": stem + "__D.pth", "size": 10, "src": "D_2333333.pth", "dst": "D_2333333.pth"},
                             {"kind": "weight", "name": stem + "__w.pth", "size": 10, "src": "x_%de_%ds.pth" % (ep, ep * 10), "dst": "x_%de_%ds.pth" % (ep, ep * 10)}]}
            http_post(base + "/train_ckpt?job_id=%s&name=manifest.json" % job, json.dumps(man).encode())
        left = sorted(p.name for p in (jobs / job / "ckpt").iterdir())
        assert "gen00030_0300__G.pth" in left and "gen00030_0300__D.pth" in left, left
        assert "gen00020_0200__G.pth" not in left and "gen00010_0100__G.pth" not in left, "old generation not pruned: %s" % left
        assert "G_2333333.pth" not in left and "old_1e_10s.pth" not in left and "G_demo.pth" not in left, left
        assert "manifest.json" in left and "epoch.txt" in left and "config.json" in left, left
        assert not [p.name for p in (jobs / job / "ckpt").iterdir() if ".part" in p.name]
        # static check: no checkpoint path is exposed by the receiver itself
        try:
            http_json(base + "/voice/train_jobs/%s/ckpt/G_demo.pth" % job)
            raise AssertionError("receiver served a checkpoint as JSON")
        except urllib.error.HTTPError as e:
            assert e.code == 404
        return "port %d, 8 MB roundtrip ok, bad names rejected, prune keeps 2 generations" % port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001
            proc.kill()


# --------------------------------------------------------------------------- #
# 2. static server rooted at the app root serves the checkpoint files
# --------------------------------------------------------------------------- #
def test_static_serving(tmp: Path):
    port = free_port()
    root = tmp / "app_root"
    ck = root / "voice" / "train_jobs" / "jobA" / "ckpt"
    ck.mkdir(parents=True)
    (ck / "G_x.pth").write_bytes(b"GEN" * 1000)
    (ck / "epoch.txt").write_text("epoch=7/10 job=jobA\n", encoding="utf-8")

    class Quiet(SimpleHTTPRequestHandler):
        def log_message(self, *a):  # noqa: D401
            pass

    def handler(*a, **kw):
        return Quiet(*a, directory=str(root), **kw)

    httpd = ThreadingHTTPServer(("127.0.0.1", port), handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        # same relative URL the runtime uses over the reverse tunnel
        url = "http://127.0.0.1:%d/voice/train_jobs/jobA/ckpt/G_x.pth" % port
        with urllib.request.urlopen(url, timeout=10) as r:
            assert r.read() == b"GEN" * 1000
        with urllib.request.urlopen("http://127.0.0.1:%d/voice/train_jobs/jobA/ckpt/epoch.txt" % port, timeout=10) as r:
            assert r.read().decode().startswith("epoch=7/10")
        return "GET /voice/train_jobs/<job>/ckpt/<name> via root=%s" % root.name
    finally:
        httpd.shutdown()
        httpd.server_close()


# --------------------------------------------------------------------------- #
# 3. train_runner resume with a fake engine + fake standard_train
# --------------------------------------------------------------------------- #
FAKE_STANDARD_TRAIN = r'''# -*- coding: utf-8 -*-
"""Fake standard_train.py for smoke_train_resume.py (no torch/Applio).

Mimics the checkpoint contract of the real standard_train.py + Applio train.py:
  * --name/--runs determine the run dir; --fresh clears it and starts at epoch 1;
  * continuing (G_*/D_* present) starts at the epoch after the newest
    <name>_<epoch>e_<step>s.pth weight file;
  * like Applio with save_only_latest=True, G_2333333.pth / D_2333333.pth are
    constant names OVERWRITTEN in place every epoch (not new names per epoch!);
    <name>_<epoch>e_<step>s.pth is a new file per saved epoch;
  * prints "@@ {"epoch": e}" and at the end exports out/{meta.json,voice.onnx,
    index.npy} + "@@ {"done": out}".
"""
import argparse, json, os, re, shutil, sys, time
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("--name", required=True)
ap.add_argument("--dataset", required=True)
ap.add_argument("--runs", required=True)
ap.add_argument("--out", required=True)
ap.add_argument("--epochs", type=int, default=10)
ap.add_argument("--batch", type=int, default=8)
ap.add_argument("--basis", default="titan")
ap.add_argument("--tools", default="")
ap.add_argument("--owner", default="")
ap.add_argument("--fresh", action="store_true")
ap.add_argument("--no-gpu-cache", action="store_true")
a = ap.parse_args()
run = Path(a.runs) / a.name
run.mkdir(parents=True, exist_ok=True)
log = Path(os.environ.get("FAKE_TRAINER_LOG", str(run.parent.parent / "fake_trainer.log")))
def say(msg):
    with open(log, "a", encoding="utf-8") as f:
        f.write(msg + "\n")
if a.fresh:
    shutil.rmtree(run, ignore_errors=True)
    run.mkdir(parents=True, exist_ok=True)
    say("FRESH start")
weights = sorted(run.glob("%s_*e_*s.pth" % a.name))
start = 1
if weights:
    last = re.search(r"_(\d+)e_(\d+)s\.pth$", weights[-1].name)
    if last:
        start = int(last.group(1)) + 1
        say("RESUME from epoch %d (found %s)" % (start, ",".join(sorted(p.name for p in run.glob("G_*.pth")))))
if start == 1 and not weights:
    say("NO_CKPT start epoch 1")
(run / "config.json").write_text(json.dumps({"name": a.name, "epochs": a.epochs}), encoding="utf-8")
(run / "model_info.json").write_text(json.dumps({"sr": 48000}), encoding="utf-8")
print("@@ " + json.dumps({"step": 2, "of": 5, "label": "Training"}), flush=True)
total = a.epochs
for e in range(start, min(start + 2, total + 1)):
    time.sleep(0.15)
    # constant names overwritten in place (like Applio save_only_latest=True)
    (run / "G_2333333.pth").write_bytes(("G" * 50000 + str(e)).encode())
    (run / "D_2333333.pth").write_bytes(("D" * 50000 + str(e)).encode())
    (run / ("%s_%de_%ds.pth" % (a.name, e, e * 100))).write_bytes(("W" * 20000 + str(e)).encode())
    print("@@ " + json.dumps({"epoch": e}), flush=True)
    say("EPOCH %d" % e)
out = Path(a.out)
out.mkdir(parents=True, exist_ok=True)
(out / "meta.json").write_text(json.dumps({"epochs": total, "trained_epochs": total}), encoding="utf-8")
(out / "voice.onnx").write_bytes(b"ONNX" * 1000)
(out / "index.npy").write_bytes(b"IDX" * 100)
print("@@ " + json.dumps({"step": 5, "of": 5, "label": "Exporting voice"}), flush=True)
print("@@ " + json.dumps({"done": str(out)}), flush=True)
'''
# the fake trainer needs re; add import at top when writing
FAKE_STANDARD_TRAIN = FAKE_STANDARD_TRAIN.replace("import argparse, json, os, shutil, sys, time",
                                                  "import argparse, json, os, re, shutil, sys, time")
# the fake trainer writes G_/D_ names as G_<e>e_<step>s.pth, which _suffix_numbers parses as epoch=e


def make_fake_engine(engine: Path):
    (engine / "tools").mkdir(parents=True, exist_ok=True)
    (engine / "applio").mkdir(parents=True, exist_ok=True)
    (engine / "tools" / "standard_train.py").write_text(FAKE_STANDARD_TRAIN, encoding="utf-8")
    # The runner runs <engine>/venv/bin/python.  On Linux that is a real
    # interpreter; on Windows a venv is made by `python -m venv` (real python.exe
    # launcher + pyvenv.cfg) and its Scripts/ dir is renamed to bin/ so the same
    # runner path works.  (The real engine runs on Linux Colab.)
    py_exe = Path(sys.executable).resolve()
    venv = engine / "venv"
    if os.name == "nt":
        subprocess.run([str(py_exe), "-m", "venv", "--without-pip", str(venv)], check=True,
                       capture_output=True, timeout=180)
        scripts = venv / "Scripts"
        if scripts.is_dir() and not (venv / "bin").exists():
            scripts.rename(venv / "bin")
    else:
        (venv / "bin").mkdir(parents=True, exist_ok=True)
        wrapper = venv / "bin" / "python"
        wrapper.write_text("#!/bin/sh\nexec %s \"$@\"\n" % sys.executable, encoding="utf-8")
        try:
            wrapper.chmod(0o755)
        except OSError:
            pass


def run_runner(engine: Path, jobs: Path, job_id: str, name: str, upload_port: int, pc_port: int,
               log_path: Path, epochs: int = 6, interval: float = 0.1, extra: list | None = None):
    cmd = [PY, str(TRAIN_DIR / "train_runner.py"),
           "--job-id", job_id, "--voice-id", "demo_voice", "--name", name, "--voice-name", "Демо",
           "--epochs", str(epochs), "--batch", "4",
           "--manifest-url", "http://127.0.0.1:%d/voice/train_jobs/%s/dataset_manifest.json" % (pc_port, job_id),
           "--dataset-base-url", "http://127.0.0.1:%d/voice/train_jobs/%s/dataset" % (pc_port, job_id),
           "--upload-url", "http://127.0.0.1:%d/upload" % upload_port,
           "--pc-url", "http://127.0.0.1:%d" % pc_port,
           "--ckpt-url", "http://127.0.0.1:%d" % upload_port,
           "--ckpt-interval", str(interval),
           "--engine", str(engine), "--jobs", str(jobs)]
    if extra:
        cmd += extra
    env = dict(os.environ, FAKE_TRAINER_LOG=str(log_path), PYTHONUNBUFFERED="1")
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=240, env=env,
                       encoding="utf-8", errors="replace")
    return r


def test_runner_resume(tmp: Path):
    job_id = "demo_voice_20261231_130000"
    name = "demo_voice"
    engine = tmp / "engine"
    make_fake_engine(engine)
    app_root = tmp / "app_root"
    job_root = app_root / "voice" / "train_jobs" / job_id
    ds = job_root / "dataset"
    ds.mkdir(parents=True)
    import wave
    with wave.open(str(ds / "000.wav"), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(48000)
        w.writeframes(b"\x01\x00" * 2400)   # 0.05 s of near-silence (valid WAV for reference.wav)
    wav_size = (ds / "000.wav").stat().st_size
    (job_root / "dataset_manifest.json").write_text(json.dumps([{"name": "000.wav", "size": wav_size}]), encoding="utf-8")

    st_port = free_port()
    up_port = free_port()
    # static server rooted at app_root (mirrors the 19000 server rooted at WS)
    class Quiet(SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass

    def handler(*a, **kw):
        return Quiet(*a, directory=str(app_root), **kw)

    httpd = ThreadingHTTPServer(("127.0.0.1", st_port), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    recv_log = open(tmp / "receiver.log", "w", encoding="utf-8")
    up = subprocess.Popen([PY, str(VOICE_DIR / "rvc_upload_server.py"), "--port", str(up_port),
                           "--dir", str(tmp / "incoming"), "--jobs-dir", str(app_root / "voice" / "train_jobs")],
                          stdout=recv_log, stderr=subprocess.STDOUT, text=True)
    try:
        assert wait_http("http://127.0.0.1:%d/health" % up_port), "receiver did not start"
        jobs1 = tmp / "vm1" / "jobs"          # first "VM"
        flog = tmp / "fake1.log"
        r1 = run_runner(engine, jobs1, job_id, name, up_port, st_port, flog, epochs=6, interval=0.1)
        assert r1.returncode == 0, "runner run 1 rc=%d\n%s\n%s" % (r1.returncode, r1.stdout[-3000:], r1.stderr[-1500:])
        prog1 = json.loads((jobs1 / job_id / "progress.json").read_text(encoding="utf-8"))
        assert prog1.get("state") == "done", prog1
        assert prog1.get("ckpt_uploaded", 0) >= 1, "no checkpoint uploaded: %s" % prog1
        # PC has the latest complete generation: generation-specific names +
        # manifest; the epoch note is uploaded last.
        ck = app_root / "voice" / "train_jobs" / job_id / "ckpt"
        names = sorted(p.name for p in ck.iterdir())
        assert "manifest.json" in names and "config.json" in names and "epoch.txt" in names, names
        man = json.loads((ck / "manifest.json").read_text(encoding="utf-8"))
        assert man.get("epoch") == 2 and man.get("stem", "").startswith("gen00002_"), man
        kinds = {f["kind"]: f for f in man["files"]}
        assert kinds["G"]["name"].endswith("__G.pth") and kinds["D"]["name"].endswith("__D.pth"), man
        assert kinds["G"]["dst"] == "G_2333333.pth" and kinds["D"]["dst"] == "D_2333333.pth", man
        assert kinds["weight"]["dst"] == "demo_voice_2e_200s.pth", man
        # the files are the complete ones (size matches the fake trainer's 50001/20001 bytes)
        assert (ck / kinds["G"]["name"]).stat().st_size == 50001, (ck / kinds["G"]["name"]).stat().st_size
        assert (ck / kinds["D"]["name"]).stat().st_size == 50001
        assert (ck / kinds["weight"]["name"]).is_file()
        # manifest + note were uploaded after the G/D files (mtime >= big files - 1)
        assert (ck / "manifest.json").stat().st_mtime >= (ck / kinds["G"]["name"]).stat().st_mtime - 1
        assert (ck / "epoch.txt").stat().st_mtime >= (ck / kinds["G"]["name"]).stat().st_mtime - 1
        note = (ck / "epoch.txt").read_text(encoding="utf-8")
        assert note.startswith("epoch=2/6"), note
        assert (tmp / "incoming" / "demo_voice.zip").is_file(), "voice.zip not uploaded"
        # --- run 2: a brand-new "VM" (empty jobs dir), same job -> resumes from PC
        jobs2 = tmp / "vm2" / "jobs"
        flog2 = tmp / "fake2.log"
        r2 = run_runner(engine, jobs2, job_id, name, up_port, st_port, flog2, epochs=6, interval=0.1)
        assert r2.returncode == 0, "runner run 2 rc=%d\n%s\n%s" % (r2.returncode, r2.stdout[-3000:], r2.stderr[-1500:])
        log2 = flog2.read_text(encoding="utf-8")
        assert "RESUME from epoch 3" in log2, "fake trainer did not resume from epoch 3:\n" + log2
        assert "FRESH start" not in log2 and "NO_CKPT" not in log2, log2
        assert "EPOCH 1" not in log2 and "EPOCH 2" not in log2, log2
        assert "EPOCH 3" in log2 and "EPOCH 4" in log2, log2
        # pulled files landed in the new run dir under the CANONICAL names the
        # trainer expects (G_2333333.pth / D_2333333.pth / weight / config)
        run2 = jobs2 / job_id / "runs" / name
        assert (run2 / "G_2333333.pth").is_file() and (run2 / "D_2333333.pth").is_file(), "checkpoint not pulled"
        # run2 trained epochs 3 and 4 overwriting the constant-name G/D in place
        assert (run2 / "G_2333333.pth").read_bytes().endswith(b"4"), "run2 G is not epoch 4"
        assert (run2 / "demo_voice_2e_200s.pth").is_file() and (run2 / "demo_voice_4e_400s.pth").is_file()
        assert (run2 / "config.json").is_file()
        assert not list(run2.glob("gen*__*.pth")), "PC-named files leaked into the run dir"
        prog2 = json.loads((jobs2 / job_id / "progress.json").read_text(encoding="utf-8"))
        assert prog2.get("state") == "done", prog2
        # the final generation reached the PC too (epoch 4)
        man4 = json.loads((ck / "manifest.json").read_text(encoding="utf-8"))
        assert man4.get("epoch") == 4, man4
        assert (ck / "epoch.txt").read_text(encoding="utf-8").startswith("epoch=4/6")
        # run 2 also uploaded its generation-specific pair (epoch 4) and weight
        names4 = sorted(p.name for p in ck.iterdir())
        assert "gen00004_0400__G.pth" in names4 and "gen00004_0400__D.pth" in names4, names4
        assert "gen00004_0400__w.pth" in names4, names4
        kinds4 = {f["kind"]: f for f in man4["files"]}
        assert kinds4["weight"]["name"] == "gen00004_0400__w.pth", kinds4
        assert kinds4["weight"]["dst"] == "demo_voice_4e_400s.pth", kinds4
        assert (ck / "gen00004_0400__w.pth").stat().st_size == 20001
        # older generation 2 was pruned by the receiver when manifest 4 arrived
        # (the manifest always names a complete generation, so one is enough)
        assert not (ck / "gen00002_0200__G.pth").exists(), "old generation not pruned: %s" % names4
        return "run1 uploaded gen ep2, run2 resumed at ep3 from canonical PC ckpt and finished; ckpt files: %s" % ",".join(names4)
    finally:
        httpd.shutdown()
        httpd.server_close()
        up.terminate()
        try:
            up.wait(timeout=5)
        except Exception:  # noqa: BLE001
            up.kill()


def test_runner_compat(tmp: Path):
    """Backward compatibility: old-format PC checkpoint (no manifest, canonical
    names) is resumed; a local run dir ahead of the PC is never rolled back."""
    job_id = "demo_compat_20261231_140000"
    name = "demo_compat"
    engine = tmp / "engine"
    make_fake_engine(engine)
    app_root = tmp / "app_root"
    job_root = app_root / "voice" / "train_jobs" / job_id
    ds = job_root / "dataset"
    ds.mkdir(parents=True)
    import wave
    with wave.open(str(ds / "000.wav"), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(48000)
        w.writeframes(b"\x01\x00" * 2400)
    (job_root / "dataset_manifest.json").write_text(
        json.dumps([{"name": "000.wav", "size": (ds / "000.wav").stat().st_size}]), encoding="utf-8")
    st_port, up_port = free_port(), free_port()

    class Quiet(SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", st_port), lambda *a, **kw: Quiet(*a, directory=str(app_root), **kw))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    recv_log = open(tmp / "receiver.log", "w", encoding="utf-8")
    up = subprocess.Popen([PY, str(VOICE_DIR / "rvc_upload_server.py"), "--port", str(up_port),
                           "--dir", str(tmp / "incoming"), "--jobs-dir", str(app_root / "voice" / "train_jobs")],
                          stdout=recv_log, stderr=subprocess.STDOUT, text=True)
    try:
        assert wait_http("http://127.0.0.1:%d/health" % up_port), "receiver did not start"
        # OLD-format PC checkpoint: canonical names + weights + config + epoch.txt, NO manifest
        ck = job_root / "ckpt"
        ck.mkdir(parents=True)
        (ck / "G_2333333.pth").write_bytes(b"G" * 50000 + b"2")
        (ck / "D_2333333.pth").write_bytes(b"D" * 50000 + b"2")
        (ck / "demo_compat_2e_200s.pth").write_bytes(b"W" * 20000 + b"2")
        (ck / "config.json").write_text('{"name":"demo_compat"}', encoding="utf-8")
        (ck / "epoch.txt").write_text("epoch=2/6 job=%s\n" % job_id, encoding="utf-8")

        # 1) fresh VM, old-format PC checkpoint -> resumes at epoch 3
        jobs1 = tmp / "vm1" / "jobs"
        flog = tmp / "fake1.log"
        r1 = run_runner(engine, jobs1, job_id, name, up_port, st_port, flog, epochs=6, interval=0.1)
        assert r1.returncode == 0, "runner rc=%d\n%s\n%s" % (r1.returncode, r1.stdout[-2500:], r1.stderr[-1200:])
        log1 = flog.read_text(encoding="utf-8")
        assert "RESUME from epoch 3" in log1, "old-format PC checkpoint not resumed:\n" + log1
        run1 = jobs1 / job_id / "runs" / name
        assert (run1 / "G_2333333.pth").read_bytes().endswith(b"4")  # continued 3..4
        assert (run1 / "demo_compat_2e_200s.pth").is_file()

        # 2) same VM restart: local run dir has epochs 3,4 (ahead of PC epoch 2)
        #    -> must keep local G/D (epoch 4), NOT overwrite with PC epoch 2;
        #    the fake trainer continues at epoch 5.
        flog2 = tmp / "fake2.log"
        r2 = run_runner(engine, jobs1, job_id, name, up_port, st_port, flog2, epochs=6, interval=0.1)
        assert r2.returncode == 0, "runner rc=%d\n%s\n%s" % (r2.returncode, r2.stdout[-2500:], r2.stderr[-1200:])
        log2 = flog2.read_text(encoding="utf-8")
        assert "RESUME from epoch 5" in log2, "local-ahead run dir was rolled back:\n" + log2
        assert (run1 / "G_2333333.pth").read_bytes().endswith(b"6")  # 5..6 after second run
        return "old-format PC ckpt resumed at ep3; same-VM rerun kept local epoch 4 and continued at ep5"
    finally:
        httpd.shutdown()
        httpd.server_close()
        up.terminate()
        try:
            up.wait(timeout=5)
        except Exception:  # noqa: BLE001
            up.kill()


# --------------------------------------------------------------------------- #
# 4. recovery decision helper + lost detection
# --------------------------------------------------------------------------- #
def test_recovery_decision():
    import train_manager as tm

    # not lost long enough -> wait
    d = tm.train_recover_decide(fails=3, attempts=0, cancelled=False, lost_seconds=30.0)
    assert d["action"] == "wait", d
    # lost past threshold -> first attempt with first backoff
    d = tm.train_recover_decide(fails=15, attempts=0, cancelled=False, lost_seconds=80.0)
    assert d["action"] == "recover" and d["attempt"] == 1 and d["sleep"] == 5, d
    assert "T4 потеряна" in d["message"] and "другой аккаунт" in d["message"], d
    # backoff grows: 5, 15, 30, 60
    sleeps = [tm.train_recover_decide(attempts=k, lost_seconds=999)["sleep"] for k in range(4)]
    assert sleeps == [5.0, 15.0, 30.0, 60.0], sleeps
    # bound: after RECOVER_MAX_ATTEMPTS -> fail
    d = tm.train_recover_decide(attempts=tm.RECOVER_MAX_ATTEMPTS, lost_seconds=999)
    assert d["action"] == "fail" and "4" in d["error"], d
    # cancelled -> never reconnect, regardless of attempts/lost time
    for att in (0, 2, 99):
        d = tm.train_recover_decide(fails=99, attempts=att, cancelled=True, lost_seconds=9999)
        assert d["action"] == "cancelled", d
    # hard failure -> recover immediately (no waiting)
    d = tm.train_recover_decide(fails=0, attempts=0, lost_seconds=0.0, hard_failure=True)
    assert d["action"] == "recover", d
    # threshold override
    d = tm.train_recover_decide(lost_seconds=10.0, threshold_s=5.0)
    assert d["action"] == "recover" and d["sleep"] == 5.0, d

    # classify_status_result: real job state vs lost vs empty
    ok_prog = {"state": "running", "step": 2, "label": "Обучение", "epoch": 5}
    assert tm.classify_status_result(0, "TRAIN_PROGRESS " + json.dumps(ok_prog), ok_prog) == "ok"
    assert tm.classify_status_result(0, "TRAIN_PROGRESS {\"state\": \"unreachable\"}", {"state": "unreachable"}) == "lost"
    assert tm.classify_status_result(0, "TRAIN_PROGRESS {\"state\": \"missing\"}", {"state": "missing"}) == "lost"
    assert tm.classify_status_result(1, 'TRAIN_PROGRESS {"state":"unreachable"}', None) == "lost"
    assert tm.classify_status_result(1, "Session 'rvc' not found", None) == "lost"
    assert tm.classify_status_result(1, "", None) == "empty"
    assert tm.classify_status_result(1, "нет туннеля к Colab", None) == "lost"
    assert tm.classify_status_result(1, "Connection reset by peer", None) == "lost"
    # looks_lost: transport/session errors only; real errors are not reconnectable
    assert tm.looks_lost("нет туннеля к Colab (сначала запусти голос)")
    assert tm.looks_lost("Session 'rvc' not found")
    assert tm.looks_lost("SETUP_FAIL нет туннеля к Colab")
    assert not tm.looks_lost("SETUP_FAIL No GPU runtime")
    assert not tm.looks_lost("SETUP_FAIL не удалось запустить установку")
    assert not tm.looks_lost("TRAIN_FAIL тренер сразу завершился")
    assert not tm.looks_lost("TRAIN_FAIL движок обучения не установлен")
    return "wait/recover(5,15,30,60)/fail(4)/cancelled/hard + 14 classifier cases"


# --------------------------------------------------------------------------- #
# 5. rename / no-Mimicore check
# --------------------------------------------------------------------------- #
def test_rename_clean():
    assert (TRAIN_DIR / "standard_train.py").is_file(), "standard_train.py missing"
    assert not (TRAIN_DIR / "mimicore_train.py").exists(), "mimicore_train.py still exists"
    assert not (TRAIN_DIR / "notebook_cell1.py").exists(), "legacy notebook_cell1.py still exists"
    files = list(TRAIN_DIR.glob("*.py")) + [VOICE_DIR / "train_manager.py", VOICE_DIR / "rvc_upload_server.py"]
    # only the training section of colab_runtime.py is in scope; other sections are checked by the lead
    cr = (VOICE_DIR / "colab_runtime.py").read_text(encoding="utf-8", errors="replace")
    cr_train = cr[cr.find("native training transport"):]
    # legacy fallback only: ui-dev renames voices.scan_mimicore -> scan_standard;
    # the old name is kept as a getattr fallback so either state of voices.py works.
    hits = []
    for p in files:
        txt = p.read_text(encoding="utf-8", errors="replace")
        for m in re.finditer(r"mimicore", txt, re.I):
            line = txt[:m.start()].count("\n") + 1
            if p.name == "train_manager.py" and "getattr(voices" in txt.splitlines()[line - 1]:
                continue  # compatibility lookup of the pre-rename voices.py helper
            hits.append("%s:%d" % (p.name, line))
    if re.search(r"mimicore", cr_train, re.I):
        hits.append("colab_runtime.py(training)")
    assert not hits, "Mimicore mentions remain: %s" % hits
    # references to the old trainer name are gone everywhere
    for p in files + [VOICE_DIR / "colab_runtime.py"]:
        txt = p.read_text(encoding="utf-8", errors="replace")
        assert "mimicore_train" not in txt, p.name
    # standard_train is referenced by the pipelined files
    assert "standard_train.py" in (TRAIN_DIR / "train_runner.py").read_text(encoding="utf-8")
    assert "standard_train.py" in (TRAIN_DIR / "train_setup.py").read_text(encoding="utf-8")
    assert "standard_train.py" in cr_train, "colab_runtime training section still pushes the old tool"
    # colab_runtime cancel matches standard_train.py
    assert "'standard_train.py' in cl" in cr_train
    # MIMICORE_* constants renamed
    for p in files:
        assert "MIMICORE_" not in p.read_text(encoding="utf-8", errors="replace"), p.name
    return "standard_train.py present, no mimicore mentions in %d files + training section" % len(files)


def test_compile():
    mods = list(TRAIN_DIR.glob("*.py")) + [VOICE_DIR / "train_manager.py", VOICE_DIR / "rvc_upload_server.py",
                                           VOICE_DIR / "colab_runtime.py"]
    bad = []
    for p in mods:
        try:
            compile(p.read_text(encoding="utf-8"), str(p), "exec")
        except SyntaxError as e:
            bad.append("%s: %s" % (p.name, e))
    assert not bad, bad
    return "%d modules compile" % len(mods)


def test_shipped_server_flags():
    """ensure_file_servers launches the restricted file server + receiver."""
    cr = (VOICE_DIR / "colab_runtime.py").read_text(encoding="utf-8", errors="replace")
    sec = cr[cr.find("def ensure_file_servers"):cr.find("def vox_models_ready")]
    assert "--jobs-dir" in sec, "ensure_file_servers does not pass --jobs-dir to the receiver"
    assert '"--root", WS' in sec, "file server is not rooted at WS"
    assert "pc_file_server.py" in sec, "file server is not the restricted pc_file_server"
    assert "http.server" not in sec, "static server must be the restricted file server, not http.server"
    # the restricted server must refuse the secret/account trees
    pfs = (VOICE_DIR / "pc_file_server.py").read_text(encoding="utf-8", errors="replace")
    assert "voice/accounts/" in pfs and "not found" in pfs
    assert "voice/voices/voices.json" in pfs
    # runner gets the PC endpoints from train_start
    ts = cr[cr.find("def train_start"):cr.find("def train_status")]
    assert "'--pc-url'" in ts and "'--ckpt-url'" in ts and "'--ckpt-interval'" in ts, "train_start misses ckpt args"
    return "restricted file server root=WS; receiver gets --jobs-dir; train_start passes --pc-url/--ckpt-url/--ckpt-interval"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--keep", action="store_true", help="keep the temp dir for inspection")
    a = ap.parse_args(argv)
    print("python:", PY)
    print("train dir:", TRAIN_DIR)
    tmp = Path(tempfile.mkdtemp(prefix="vl_train_resume_"))
    try:
        check("compile all training modules", test_compile)
        check("rename: standard_train + no Mimicore mentions", test_rename_clean)
        check("upload receiver: /train_ckpt roundtrip + validation", lambda: test_upload_server(tmp / "srv"))
        check("static server serves /voice/train_jobs/<job>/ckpt/<name>", lambda: test_static_serving(tmp / "static"))
        check("runner: checkpoint upload + cross-VM resume with fake trainer", lambda: test_runner_resume(tmp / "resume"))
        check("runner: old-format PC ckpt + local-ahead (same-VM) resume", lambda: test_runner_compat(tmp / "compat"))
        check("recovery decision helper + lost detection", test_recovery_decision)
        check("wiring: static root / receiver --jobs-dir / train_start ckpt args", test_shipped_server_flags)
    finally:
        if a.keep:
            print("kept temp dir:", tmp)
        else:
            shutil.rmtree(tmp, ignore_errors=True)
    passed = sum(1 for _n, ok, _d in RESULTS if ok)
    print("\n%d/%d checks passed" % (passed, len(RESULTS)))
    if passed != len(RESULTS):
        for n, ok, d in RESULTS:
            if not ok:
                print("  FAILED:", n, d)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
