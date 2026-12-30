# -*- coding: utf-8 -*-
"""Bootstrap the RVC streaming server on a Colab T4 runtime.

Steps:
  1. verify GPU
  2. install onnxruntime-gpu + scipy/soundfile/requests
  3. unpack the voice pack ZIP (expected at /content/RVC-Voice-Cloud-Pack.zip,
     uploaded by the launcher; if absent, download from mirror parts)
  4. create /content/voices and seed it with rvc_voice from the pack
     (voice.onnx, index.npy, rvc.json, meta.json, reference.wav)
  5. start server_streaming.py detached on 127.0.0.1:8765 in multi-voice mode
     (--voices-dir /content/voices --models-dir /content/cloud-pack/voice)
     and wait until ready

Additional voices are pulled on demand from this PC over the reverse SSH
forward (127.0.0.1:19000) by rvc_voices_sync.sh and activated with POST /voice.

The local launcher then opens an SSH tunnel to 127.0.0.1:8765 and starts the
streaming client. No Cloudflare tunnel and no Google Drive mount are needed.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

# Mirror parts (only used if the launcher did not upload the zip). Links expire.
PARTS = [
    "https://tmpfiles.org/wUAPP9DN3MRG/part0.bin",
    "https://tmpfiles.org/wmAmPGDrY4oF/part1.bin",
    "https://tmpfiles.org/wPAJPPDD1pMX/part2.bin",
    "https://tmpfiles.org/wRAFPeD2u4K6/part3.bin",
]
PART_SIZES = [97443052, 97443052, 97443052, 97443049]
PARTS_EXPECTED = 389772205

ROOT = Path("/content/rvc-cloud")
PACK = Path("/content/cloud-pack")
VOICE = PACK / "voice"
VOICES = Path("/content/voices")
ZIP_LOCAL = Path("/content/RVC-Voice-Cloud-Pack.zip")
PORT = 8765
LOG = Path("/content/rvc-bootstrap.log")
BOOT_VOICE = os.environ.get("RVC_BOOT_VOICE", "rvc_voice").strip() or "rvc_voice"
VOICE_FILES = ("voice.onnx", "index.npy", "rvc.json", "meta.json", "reference.wav")
SHARED_BASE = ("contentvec.onnx", "rmvpe.onnx", "mel_basis.npy")


def log(msg):
    line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def download(url, dst, tries=3):
    """tmpfiles.org page embeds a short-lived signed /dl/<tok>/<id>/<name> link."""
    import requests
    last = None
    ua = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0 Safari/537.36"}
    for i in range(tries):
        try:
            with requests.Session() as s:
                s.headers.update(ua)
                page = s.get(url, timeout=60)
                page.raise_for_status()
                links = re.findall(r'https?://[^"\'\s<>]+/dl/[^"\'\s<>]+', page.text)
                signed = [l for l in links if re.search(r"/dl/\d+\.[0-9a-f]+/", l)]
                dl_url = signed[0] if signed else url
                with s.get(dl_url, stream=True, timeout=120) as r:
                    r.raise_for_status()
                    with open(dst, "wb") as f:
                        for chunk in r.iter_content(1 << 20):
                            f.write(chunk)
            return dst.stat().st_size
        except Exception as e:  # noqa: BLE001
            last = e
            log("download retry %d for %s: %r" % (i, url, e))
            time.sleep(3)
    raise RuntimeError("download failed: %s: %r" % (url, last))


def seed_voices():
    """Create /content/voices and copy rvc_voice from the pack (idempotent)."""
    VOICES.mkdir(parents=True, exist_ok=True)
    vdir = VOICES / "rvc_voice"
    if (vdir / "voice.onnx").is_file() and (vdir / "index.npy").is_file():
        log("voices: rvc_voice already seeded")
    else:
        vdir.mkdir(parents=True, exist_ok=True)
        for fn in VOICE_FILES:
            src = VOICE / fn
            if src.is_file():
                shutil.copy2(src, vdir / fn)
        log("voices: seeded rvc_voice from pack (%s)" % ", ".join(sorted(x.name for x in vdir.iterdir())))
    # registry: keep existing voices.json if valid, else create one
    reg_path = VOICES / "voices.json"
    reg = {"default": "rvc_voice", "voices": []}
    try:
        if reg_path.is_file():
            old = json.loads(reg_path.read_text(encoding="utf-8"))
            if isinstance(old, dict):
                reg.update(old)
                if not isinstance(reg.get("voices"), list):
                    reg["voices"] = []
    except Exception:  # noqa: BLE001
        pass
    if not any(isinstance(v, dict) and v.get("id") == "rvc_voice" for v in reg["voices"]):
        rvc = {}
        try:
            rvc = json.loads((vdir / "rvc.json").read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            pass
        reg["voices"].insert(0, {
            "id": "rvc_voice",
            "name": "rvc_voice",
            "base": rvc.get("base", "titan_medium"),
            "epochs": rvc.get("epochs", 0),
            "f0_median": rvc.get("f0_median", 0),
            "register": rvc.get("register", ""),
            "source": rvc.get("source", "mimicore-trainer"),
            "created_at": "",
        })
    if reg.get("default") not in {v.get("id") for v in reg["voices"] if isinstance(v, dict)}:
        reg["default"] = "rvc_voice"
    tmp = reg_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(reg, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, reg_path)
    log("voices: registry default=%s, %d entries" % (reg.get("default"), len(reg["voices"])))


log("bootstrap start on %s" % os.uname().nodename)
gpu = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
                     capture_output=True, text=True).stdout.strip()
log("GPU: " + gpu)
if not shutil.which("nvidia-smi"):
    raise SystemExit("NO GPU")

# 0. kill stale server
subprocess.run(["pkill", "-f", "server_streaming.py"], capture_output=True)
time.sleep(1)

# 1. deps
for pkg in (["onnxruntime-gpu", "scipy", "soundfile", "requests"], ["onnxruntime", "scipy", "soundfile", "requests"]):
    r = subprocess.run([sys.executable, "-m", "pip", "install", "-q", *pkg], capture_output=True, text=True)
    if r.returncode == 0:
        log("pip ok: " + " ".join(pkg)); break
    log("pip failed for %s: %s" % (pkg[0], (r.stderr or "")[-300:]))

# 2. voice pack: uploaded zip -> mirror parts
if not (VOICE / "voice.onnx").exists():
    if ZIP_LOCAL.exists() and ZIP_LOCAL.stat().st_size != PARTS_EXPECTED:
        log("removing stale zip of %d bytes" % ZIP_LOCAL.stat().st_size)
        ZIP_LOCAL.unlink()
    if not ZIP_LOCAL.exists():
        parts_dir = Path("/content/_parts"); parts_dir.mkdir(parents=True, exist_ok=True)
        with open(ZIP_LOCAL, "wb") as out:
            for i, u in enumerate(PARTS):
                pp = parts_dir / ("part%d.bin" % i)
                if pp.exists() and pp.stat().st_size != PART_SIZES[i]:
                    log("  part %d wrong size (%d), removing" % (i, pp.stat().st_size))
                    pp.unlink()
                if not pp.exists():
                    log("downloading part %d... (%s)" % (i, u))
                    sz = download(u, pp)
                    log("  part %d: %d bytes" % (i, sz))
                    if sz != PART_SIZES[i]:
                        raise SystemExit("part %d size mismatch: %d != %d" % (i, sz, PART_SIZES[i]))
                else:
                    log("  part %d cached" % i)
                with open(pp, "rb") as f:
                    shutil.copyfileobj(f, out, length=4 << 20)
        log("assembled zip: %d bytes (expected %d)" % (ZIP_LOCAL.stat().st_size, PARTS_EXPECTED))
        if ZIP_LOCAL.stat().st_size != PARTS_EXPECTED:
            raise SystemExit("zip size mismatch")
    tmpdir = Path("/content/_pack_extract")
    shutil.rmtree(tmpdir, ignore_errors=True); tmpdir.mkdir(parents=True)
    with zipfile.ZipFile(ZIP_LOCAL) as z:
        bad = z.testzip()
        if bad:
            raise SystemExit("corrupt zip entry: %s" % bad)
        z.extractall(tmpdir)
    cand = None
    for p in tmpdir.rglob("voice.onnx"):
        if p.parent.name == "voice":
            cand = p.parent; break
    if not cand:
        raise SystemExit("voice.onnx not found in archive")
    shutil.rmtree(PACK, ignore_errors=True); PACK.mkdir(parents=True)
    shutil.move(str(cand), str(VOICE))
    shutil.rmtree(tmpdir, ignore_errors=True)

log("voice dir: " + ", ".join(sorted(x.name for x in VOICE.iterdir())))
if not (VOICE / "voice.onnx").exists():
    raise SystemExit("model missing")
missing_base = [f for f in SHARED_BASE if not (VOICE / f).is_file()]
if missing_base:
    raise SystemExit("shared base models missing: %s" % ", ".join(missing_base))

# 3. multi-voice library seeded from the pack
seed_voices()

# 4. start server detached in multi-voice mode
srv_log = "/content/rvc-server.log"
env = dict(os.environ, PYTHONUNBUFFERED="1", OMP_NUM_THREADS="8")
srv = subprocess.Popen(
    ["nohup", sys.executable, "-u", str(ROOT / "server_streaming.py"),
     "--port", str(PORT), "--voices-dir", str(VOICES), "--models-dir", str(VOICE),
     "--voice", BOOT_VOICE,
     "--block", "0.5", "--context", "0.32", "--fade", "0.03",
     "--pitch", "12", "--index-rate", "1.0", "--index-device", "auto"],
    cwd=str(ROOT), stdout=open(srv_log, "w"), stderr=subprocess.STDOUT,
    env=env, start_new_session=True)
log("server pid %s (boot voice=%s), waiting for model load..." % (srv.pid, BOOT_VOICE))
ready = False
t0 = time.time()
while time.time() - t0 < 600:
    time.sleep(3)
    txt = open(srv_log, errors="replace").read()
    if "listening on" in txt:
        ready = True; break
    if srv.poll() is not None:
        log("server died:\n" + txt[-2500:]); break
if not ready:
    raise SystemExit("server not ready:\n" + open(srv_log, errors="replace").read()[-2500:])
log("server ready in %.0fs" % (time.time() - t0))
log("server log tail:\n" + open(srv_log, errors="replace").read()[-900:])
Path("/content/rvc_ready.flag").write_text("ok", encoding="utf-8")
log("READY")
