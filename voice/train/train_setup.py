# -*- coding: utf-8 -*-
"""Idempotent setup of the RVC training engine on a Colab T4 runtime.

Run inside the runtime kernel via `rvc_train.sh setup <account> <job_id>`:
    colab exec -s rvc -f /content/train/train_setup.py
or detached with a status file; writes /content/train/engine/setup.json
({"state":"installing|done|failed","label":...,"updated":...}) and setup.log.

Steps (the standard RVC v2 training stack):
  1. git clone IAHispano/Applio at pinned commit 821af89b... into engine/applio
  2. copy/patch tools (standard_train.py, onnx_export.py, applio_patches.py)
  3. uv venv + `uv pip install -r requirements.txt onnx` (cu128 index); requires
     Python 3.12 or 3.11 — Colab's default 3.13 has no pinned scipy 1.18 /
     torch cu128 wheels, so the venv is created from /usr/bin/python3.12.
  4. venv python core.py prerequisites --no-pretraineds-hifigan --models --no-exe
     (downloads rmvpe.pt, contentvec, fcpe/swift into applio/rvc/models)
  5. TITAN Medium G/D into applio/rvc/models/pretraineds/custom/... with exact
     size + SHA-256 verification (fail closed), downloaded in parallel
  6. verify torch.cuda.is_available() and write engine/installed.json

Idempotent: if installed.json matches (applio commit + tools version) and the
venv + TITAN files verify, setup exits immediately.
"""
from __future__ import annotations

import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import train_common as C  # noqa: E402

ENGINE = Path(os.environ.get("RVC_TRAIN_ENGINE", C.DEFAULT_ENGINE))
APPLIO = ENGINE / "applio"
VENV = ENGINE / "venv"
VPY = VENV / "bin" / "python"
TOOLS = ENGINE / "tools"
SETUP_JSON = ENGINE / "setup.json"
SETUP_LOG = ENGINE / "setup.log"
INSTALLED = ENGINE / "installed.json"
MARKER_VERSION = {"applio": C.APPLIO_COMMIT, "tools": C.STANDARD_TRAINER_VERSION, "schema": 2}

_LOG_F = None


def log(msg: str) -> None:
    line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
    print(line, flush=True)
    try:
        with open(SETUP_LOG, "a", encoding="utf-8", errors="replace") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def write_setup(state: str, label: str, error: str = "", extra: dict | None = None) -> None:
    obj = {"state": state, "label": label, "updated": C.now(), "error": error}
    if extra:
        obj.update(extra)
    C.write_json_atomic(SETUP_JSON, obj)


def _env() -> dict:
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    env["MPLBACKEND"] = "Agg"
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    return env


def find_base_python() -> str:
    """Interpreter for the training venv.

    Standard RVC training uses Colab's default python; we do the same when it is
    3.11-3.13 (current Colab is 3.13 and the pinned wheels resolve), otherwise
    fall back to /usr/bin/python3.12 (also present on Colab images).
    """
    cur = "%d.%d" % sys.version_info[:2]
    if cur in ("3.11", "3.12", "3.13"):
        return sys.executable
    for p in C.VENV_PYTHON_CANDIDATES:
        if os.path.isfile(p):
            try:
                out = subprocess.run([p, "-c", "import sys;print('%d.%d'%sys.version_info[:2])"],
                                     capture_output=True, text=True, timeout=20).stdout.strip()
                if out in ("3.12", "3.11"):
                    return p
            except Exception:  # noqa: BLE001
                pass
    return sys.executable


def _venv_imports_ok() -> bool:
    if not VPY.is_file():
        return False
    try:
        r = subprocess.run([str(VPY), "-c", "import torch, onnx, scipy, soundfile, faiss, librosa; print('ok')"],
                           capture_output=True, text=True, env=_env(), timeout=240)
        return r.returncode == 0 and "ok" in (r.stdout or "")
    except Exception:  # noqa: BLE001
        return False


def _install_venv(base_py: str) -> None:
    shutil.rmtree(VENV, ignore_errors=True)
    log("base python for venv: %s" % base_py)
    if not shutil.which("uv"):
        log("installing uv")
        rc = C.run_cmd([sys.executable, "-m", "pip", "install", "--quiet", "uv"], log=log)
        if rc != 0:
            raise RuntimeError("pip install uv failed")
    rc = C.run_cmd(["uv", "venv", "--python", base_py, str(VENV)], log=log)
    if rc != 0:
        raise RuntimeError("uv venv failed")
    if not VPY.is_file():
        raise RuntimeError("venv python missing after uv venv")
    cmd = ["uv", "pip", "install", "--python", str(VPY),
           "-r", "requirements.txt", "onnx",
           "--extra-index-url", "https://download.pytorch.org/whl/cu128",
           "--index-strategy", "unsafe-best-match"]
    rc = C.run_cmd(cmd, cwd=APPLIO, env=_env(), log=log)
    if rc != 0:
        raise RuntimeError("uv pip install failed (exit %d)" % rc)
    log("venv installed")


def check_installed() -> bool:
    """True when everything is already set up (fast idempotent path)."""
    if not VPY.is_file():
        return False
    if not (APPLIO / ".git").is_dir():
        return False
    try:
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(APPLIO),
                              capture_output=True, text=True, timeout=30).stdout.strip()
    except Exception:  # noqa: BLE001
        return False
    if head != C.APPLIO_COMMIT:
        return False
    if not (TOOLS / "standard_train.py").is_file() or not (TOOLS / "onnx_export.py").is_file():
        return False
    for kind in ("G", "D"):
        p = APPLIO / C.TITAN_SUBDIR / C.TITAN_NAMES[kind]
        size, sha = C.TITAN_FILES[kind]
        try:
            if not p.is_file() or p.stat().st_size != size:
                return False
            if C.sha256_file(p) != sha:
                return False
        except Exception:  # noqa: BLE001
            return False
    inst = C.read_json(INSTALLED, {})
    if not isinstance(inst, dict) or inst.get("applio") != MARKER_VERSION["applio"] or inst.get("tools") != MARKER_VERSION["tools"]:
        return False
    # torch + cuda quick check
    try:
        r = subprocess.run([str(VPY), "-c", "import torch,onnx; assert torch.cuda.is_available(); print(torch.__version__)"],
                           capture_output=True, text=True, timeout=120, env=_env())
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def step_clone() -> None:
    ENGINE.mkdir(parents=True, exist_ok=True)
    TOOLS.mkdir(parents=True, exist_ok=True)
    if not (APPLIO / ".git").is_dir():
        if APPLIO.exists() and any(APPLIO.iterdir()):
            shutil.rmtree(APPLIO, ignore_errors=True)
        log("cloning Applio @ %s" % C.APPLIO_COMMIT[:12])
        rc = C.run_cmd(["git", "clone", "--quiet", C.APPLIO_REPO, str(APPLIO)], log=log)
        if rc != 0:
            raise RuntimeError("git clone Applio failed (exit %d)" % rc)
    rc = C.run_cmd(["git", "checkout", "--quiet", C.APPLIO_COMMIT], cwd=APPLIO, log=log)
    if rc != 0:
        # a shallow/odd cache: fetch the pinned commit explicitly
        C.run_cmd(["git", "fetch", "--quiet", "origin", C.APPLIO_COMMIT], cwd=APPLIO, log=log)
        rc = C.run_cmd(["git", "checkout", "--quiet", C.APPLIO_COMMIT], cwd=APPLIO, log=log)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(APPLIO), capture_output=True, text=True).stdout.strip()
    if head != C.APPLIO_COMMIT:
        raise RuntimeError("Applio HEAD %s != pinned %s" % (head[:12], C.APPLIO_COMMIT[:12]))
    log("Applio HEAD ok: %s" % head[:12])


def step_tools() -> None:
    src_dirs = (HERE, HERE / "tools", HERE.parent / "trainer_ref", TOOLS)
    for fn in ("standard_train.py", "onnx_export.py", "applio_patches.py"):
        src = next((d / fn for d in src_dirs if (d / fn).is_file()), None)
        if src is None:
            raise RuntimeError("tool missing: %s" % fn)
        shutil.copy2(src, TOOLS / fn)
        log("tool %s <- %s" % (fn, src))
    C.apply_applio_patches(APPLIO, log=log)
    cfg = APPLIO / "assets" / "config.json"
    if not cfg.exists():
        tpl = APPLIO / "assets" / "config_template.json"
        if tpl.exists():
            shutil.copy2(tpl, cfg)
            log("wrote assets/config.json from template")


def step_venv() -> None:
    if _venv_imports_ok():
        log("venv already present and imports ok")
        return
    if VPY.is_file():
        log("venv incomplete; rebuilding")
    # Try Colab's default python first (the standard RVC notebook does), then 3.12/3.11.
    candidates = [find_base_python()]
    for p in C.VENV_PYTHON_CANDIDATES:
        if os.path.isfile(p) and p not in candidates:
            candidates.append(p)
    last_exc = None
    for base_py in candidates:
        try:
            _install_venv(base_py)
            if _venv_imports_ok():
                return
            last_exc = RuntimeError("venv imports check failed for base %s" % base_py)
            log(str(last_exc))
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            log("venv attempt with base %s failed: %r" % (base_py, exc))
    raise RuntimeError("could not build a working venv: %r" % (last_exc,))


def step_prereqs() -> None:
    rc = C.run_cmd([str(VPY), "core.py", "prerequisites", "--no-pretraineds-hifigan", "--models", "--no-exe"],
                   cwd=APPLIO, env=_env(), log=log, timeout=1800)
    if rc != 0:
        raise RuntimeError("core.py prerequisites failed (exit %d)" % rc)
    # sanity: rmvpe + contentvec present
    for rel in ("rvc/models/predictors/rmvpe.pt",):
        p = APPLIO / rel
        if not p.is_file() or p.stat().st_size == 0:
            raise RuntimeError("prerequisite missing: %s" % rel)
    log("prerequisites ok")


def step_titan() -> None:
    target = APPLIO / C.TITAN_SUBDIR
    target.mkdir(parents=True, exist_ok=True)
    jobs = []
    for kind in ("G", "D"):
        size, sha = C.TITAN_FILES[kind]
        p = target / C.TITAN_NAMES[kind]
        if p.is_file() and p.stat().st_size == size:
            try:
                if C.sha256_file(p) == sha:
                    log("TITAN %s already verified" % kind)
                    continue
            except Exception:  # noqa: BLE001
                pass
        jobs.append((kind, C.TITAN_URL.format(kind), p, size, sha))
    if not jobs:
        return
    log("downloading TITAN: %s" % ", ".join(j[0] for j in jobs))

    def _dl(job):
        kind, url, p, size, sha = job
        C.download_verified(url, p, size, sha, log=log)
        return kind

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futs = [pool.submit(_dl, j) for j in jobs]
        for f in concurrent.futures.as_completed(futs):
            k = f.result()
            log("TITAN %s ready" % k)


def step_verify() -> dict:
    r = subprocess.run([str(VPY), "-c",
                        "import torch,onnx,faiss,scipy,soundfile,librosa;"
                        "assert torch.cuda.is_available(),'torch.cuda.is_available() is False';"
                        "p=torch.cuda.get_device_properties(0);"
                        "print('cuda', torch.cuda.get_device_name(0), round(p.total_memory/1024**3,1), 'GB');"
                        "print('torch', torch.__version__, 'cuda', torch.version.cuda)"],
                       capture_output=True, text=True, env=_env(), timeout=180)
    log("verify: " + (r.stdout or "").strip().replace("\n", " | "))
    if r.returncode != 0:
        raise RuntimeError("venv verification failed: %s" % ((r.stderr or r.stdout or "")[-400:]))
    return {"torch": subprocess.run([str(VPY), "-c", "import torch;print(torch.__version__)"],
                                    capture_output=True, text=True).stdout.strip()}


def main() -> int:
    ENGINE.mkdir(parents=True, exist_ok=True)
    with open(SETUP_LOG, "a", encoding="utf-8") as f:
        f.write("\n=== setup start %s ===\n" % time.strftime("%Y-%m-%d %H:%M:%S"))
    log("engine dir: %s" % ENGINE)
    if not shutil.which("nvidia-smi"):
        write_setup("failed", "No GPU runtime", "nvidia-smi not found: select Runtime > T4 GPU")
        log("ERROR: no nvidia-smi")
        return 1
    log("GPU: " + subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
                                 capture_output=True, text=True).stdout.strip())
    if check_installed():
        write_setup("done", "Engine already installed", extra={"cached": True, "elapsed_s": 0})
        log("INSTALLED already valid — nothing to do")
        print("SETUP_OK")
        return 0

    t0 = time.time()
    try:
        write_setup("installing", "Cloning Applio engine")
        step_clone()
        write_setup("installing", "Applying standard training tools and patches")
        step_tools()
        write_setup("installing", "Installing Python dependencies (torch + Applio)")
        step_venv()
        write_setup("installing", "Downloading RVC prerequisites (rmvpe, contentvec)")
        step_prereqs()
        write_setup("installing", "Downloading TITAN Medium base models (~1.3 GB, sha256 verified)")
        step_titan()
        write_setup("installing", "Verifying GPU")
        info = step_verify()
        elapsed = round(time.time() - t0, 1)
        C.write_json_atomic(INSTALLED, {**MARKER_VERSION,
                                        "python": subprocess.run([str(VPY), "-c", "import sys;print(sys.version.split()[0])"],
                                                                 capture_output=True, text=True).stdout.strip(),
                                        "torch": info.get("torch", ""),
                                        "installed_at": C.now()})
        write_setup("done", "Engine ready", extra={"elapsed_s": elapsed, "cached": False})
        log("SETUP DONE in %.1fs" % elapsed)
        print("SETUP_OK")
        return 0
    except Exception as exc:  # noqa: BLE001
        log("SETUP FAILED: %r\n%s" % (exc, traceback.format_exc()[-2000:]))
        write_setup("failed", "Setup failed", error="%s: %s" % (type(exc).__name__, exc),
                    extra={"elapsed_s": round(time.time() - t0, 1)})
        print("SETUP_FAIL %s: %s" % (type(exc).__name__, exc))
        return 1


if __name__ == "__main__":
    sys.exit(main())
